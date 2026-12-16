"""Enrollment grant checks, the enrollment key file and the startup wiring."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption,
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from loom_source_worker import main
from loom_source_worker.enrollment import (
    MAX_ENROLLMENT_TOKEN_BYTES,
    enrollment_audience,
    verify_enrollment_grant,
)
from loom_source_worker.main import StartupError, _application, _parse_settings
from loom_source_worker.protocol import ConnectionBinding, ReadGrantRefused
from starlette.applications import Starlette

_ISSUER = "source-grants"


def _pem(key: Any) -> bytes:
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())


def _claims(worker_id: Any, **changes: Any) -> dict[str, Any]:
    now = int(time.time())
    claims = {
        "iss": _ISSUER,
        "aud": enrollment_audience(worker_id),
        "iat": now,
        "exp": now + 30,
        "operation": "enroll",
        "binding": {
            "org": "tenant",
            "requester": "alice",
            "worker_id": str(worker_id),
            "profile_digest": "a" * 64,
            "nonce": str(uuid4()),
            "connection_id": str(uuid4()),
            "generation": 1,
        },
    }
    claims.update(changes)
    return claims


def test_the_audience_is_loom_s_enrollment_audience() -> None:
    worker_id = uuid4()
    assert enrollment_audience(worker_id) == f"urn:loom:source-worker:{worker_id}:enrollment"


def test_a_grant_with_any_missing_claim_or_oversize_token_is_refused() -> None:
    key = Ed25519PrivateKey.generate()
    worker_id = uuid4()
    complete = _claims(worker_id)
    token = jwt.encode(complete, key, algorithm="EdDSA")
    binding, issued, expires = verify_enrollment_grant(
        token, issuer=_ISSUER, worker_id=worker_id, key=key.public_key()
    )
    assert (issued, expires) == (complete["iat"], complete["exp"])
    assert binding.model_dump(mode="json") == complete["binding"]
    for name in complete:
        partial = {k: v for k, v in complete.items() if k != name}
        with pytest.raises(ReadGrantRefused):
            verify_enrollment_grant(
                jwt.encode(partial, key, algorithm="EdDSA"),
                issuer=_ISSUER,
                worker_id=worker_id,
                key=key.public_key(),
            )
    for bad in ("", "é" + token, "a" * (MAX_ENROLLMENT_TOKEN_BYTES + 1)):
        with pytest.raises(ReadGrantRefused):
            verify_enrollment_grant(bad, issuer=_ISSUER, worker_id=worker_id, key=key.public_key())
    # A list audience, even holding the right one, is not Loom's grant.
    with pytest.raises(ReadGrantRefused):
        verify_enrollment_grant(
            jwt.encode(
                {**complete, "aud": [enrollment_audience(worker_id)]}, key, algorithm="EdDSA"
            ),
            issuer=_ISSUER,
            worker_id=worker_id,
            key=key.public_key(),
        )


def test_the_enrollment_key_file_is_one_private_ed25519_key(tmp_path: Path) -> None:
    path = tmp_path / "enrollment-key.pem"
    key = Ed25519PrivateKey.generate()
    path.write_bytes(_pem(key))
    path.chmod(0o400)
    loaded = main._read_enrollment_key(path)
    assert loaded.public_key().public_bytes_raw() == key.public_key().public_bytes_raw()
    path.chmod(0o444)
    with pytest.raises(StartupError, match="^invalid enrollment key file$"):
        main._read_enrollment_key(path)
    for value in (
        key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo),
        _pem(generate_private_key(SECP256R1())),
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(b"pw")),
        _pem(key) + _pem(key),
        key.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()),
    ):
        path.chmod(0o600)
        path.write_bytes(value)
        path.chmod(0o400)
        with pytest.raises(StartupError, match="^invalid enrollment key file$"):
            main._read_enrollment_key(path)


@pytest.fixture
def deployment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    grant_key = Ed25519PrivateKey.generate()
    files = {
        "_VERIFIER": tmp_path / "grant-verifier.pem",
        "_VAULT_TOKEN": tmp_path / "vault-token",
        "_ENROLLMENT_KEY": tmp_path / "enrollment-key.pem",
    }
    files["_VERIFIER"].write_bytes(
        grant_key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    )
    files["_VAULT_TOKEN"].write_bytes(b"synthetic-vault-token")
    files["_VAULT_TOKEN"].chmod(0o400)
    for name, path in files.items():
        monkeypatch.setattr(main, name, path)
    config = {
        "transport": "tls_proxy_unix",
        "worker_id": str(uuid4()),
        "issuer": _ISSUER,
        "vault": {"origin": "https://vault.example:8200", "mount": "worker-connections"},
        "read_limits": {
            "concurrent": 2,
            "concurrent_per_org": 1,
            "timeout_seconds": 5,
            "content_bytes": 1000,
        },
        "profiles": [
            {"organizations": ["tenant"], "config": {"endpoint": "https://mcp.example/rpc"}}
        ],
    }
    return {"config": config, "grant_key": grant_key, "files": files}


def _paths(app: Any) -> set[str]:
    return {route.path for route in app.routes}


def _key_file(path: Path, key: Ed25519PrivateKey) -> None:
    path.write_bytes(_pem(key))
    path.chmod(0o400)


def test_enrollment_is_off_unless_configured(deployment: dict[str, Any]) -> None:
    settings = _parse_settings(json.dumps(deployment["config"]).encode())
    assert settings.enrollment is False
    # No key file is read while enrollment is off.
    assert _paths(_application(settings)) == {
        "/v1/live",
        "/v1/check-access",
        "/v1/list",
        "/v1/capabilities",
        "/v1/watch",
    }


def test_configured_enrollment_serves_the_route_with_its_own_key(
    deployment: dict[str, Any],
) -> None:
    deployment["config"]["enrollment"] = True
    settings = _parse_settings(json.dumps(deployment["config"]).encode())
    with pytest.raises(StartupError, match="^invalid enrollment key file$"):
        _application(settings)
    _key_file(deployment["files"]["_ENROLLMENT_KEY"], Ed25519PrivateKey.generate())
    assert _paths(_application(settings)) == {
        "/v1/live",
        "/v1/check-access",
        "/v1/list",
        "/v1/capabilities",
        "/v1/watch",
        "/v1/enroll",
    }


def test_startup_refuses_the_grant_key_as_the_enrollment_key(deployment: dict[str, Any]) -> None:
    deployment["config"]["enrollment"] = True
    settings = _parse_settings(json.dumps(deployment["config"]).encode())
    _key_file(deployment["files"]["_ENROLLMENT_KEY"], deployment["grant_key"])
    with pytest.raises(StartupError, match="^the enrollment key must not be the grant key$"):
        _application(settings)


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_the_enrollment_switch_is_a_strict_boolean(deployment: dict[str, Any], value: Any) -> None:
    deployment["config"]["enrollment"] = value
    with pytest.raises(StartupError, match="^invalid worker configuration$"):
        _parse_settings(json.dumps(deployment["config"]).encode())


@pytest.mark.parametrize(("enrollment", "extra"), [(False, 0), (True, 4)])
def test_listener_capacity_covers_enrollment_slots_only_when_served(
    deployment: dict[str, Any], enrollment: bool, extra: int
) -> None:
    settings = _parse_settings(json.dumps(deployment["config"]).encode())
    config = main._server_config(Starlette(), settings.read_limits, enrollment=enrollment)
    assert config.limit_concurrency == 2 + extra + main._BACKLOG


def test_the_connection_binding_is_what_the_statement_attests() -> None:
    worker_id = uuid4()
    claims = _claims(worker_id)
    key = Ed25519PrivateKey.generate()
    binding, _, _ = verify_enrollment_grant(
        jwt.encode(claims, key, algorithm="EdDSA"),
        issuer=_ISSUER,
        worker_id=worker_id,
        key=key.public_key(),
    )
    raw = claims["binding"]
    assert binding.connection() == ConnectionBinding(
        worker_id=worker_id,
        org=raw["org"],
        owner=raw["requester"],
        connection_id=UUID(raw["connection_id"]),
        generation=raw["generation"],
        profile_digest=raw["profile_digest"],
    )
