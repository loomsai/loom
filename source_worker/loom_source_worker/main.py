"""Start the companion behind a TLS proxy on a private Unix socket."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import socket
import ssl
import stat
import sys
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, fields
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal
from uuid import UUID

import uvicorn
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
    load_pem_public_key,
)
from pydantic import Field, SecretStr
from starlette.applications import Starlette

from ._startup import StartupError, Strict, read_file, read_token, tls_roots
from ._syntax import https_origin, loads_once, visible_ascii
from .authorization import AuthorizationService
from .credential_store import VaultCredentialStore
from .direct_backend import ApprovedProfile, Authorization, DirectBackend
from .enrollment import ENROLLMENT_CONCURRENT, EnrollmentService
from .http_service import create_app
from .mcp_client import (
    MCPDataPolicy,
    MCPLimits,
    MCPSearchMapping,
    MCPSourceConfig,
    MCPSourceError,
    MCPToolMapping,
    validate_source_config,
)
from .read_service import ReadLimits, ReadService
from .watch import WatchRegistry

_CONFIG = Path("/etc/loom-source-worker/config.json")
_VERIFIER = Path("/etc/loom-source-worker/grant-verifier.pem")
_VAULT_CA = Path("/etc/loom-source-worker/vault-ca.pem")
_VAULT_TOKEN = Path("/run/loom-source-worker/credentials/vault-token")
_ENROLLMENT_KEY = Path("/run/loom-source-worker/credentials/enrollment-key.pem")
# The key every replica shares for a person's authorization. A profile's client secret
# is a file beside it.
_STATE_KEY = Path("/run/loom-source-worker/credentials/state-key")
_STATE_KEY_MIN_BYTES = 32
_STATE_KEY_MAX_BYTES = 4096
_SOCKET = Path("/run/loom-source-worker/socket/worker.sock")
_CONFIG_BYTES = 2 * 1024 * 1024
_MAX_ADMITTED_WIRE_BYTES = 16 * 1024 * 1024
_BACKLOG = 64


class _Vault(Strict):
    origin: str
    mount: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
    timeout_seconds: Annotated[float, Field(gt=0, le=10, allow_inf_nan=False)] = 3
    custom_ca: bool = False


class _Settings(Strict):
    transport: Literal["tls_proxy_unix"]
    worker_id: UUID
    issuer: Annotated[str, Field(min_length=1, max_length=255)]
    vault: _Vault
    read_limits: ReadLimits
    enrollment: bool = False
    profiles: Annotated[tuple[ApprovedProfile, ...], Field(min_length=1, max_length=4096)]


def _known_fields(value: Any, model: Any) -> None:
    if not isinstance(value, dict) or value.keys() - {field.name for field in fields(model)}:
        raise ValueError("unknown configuration field")


def profile_digests(raw: bytes) -> list[str]:
    """The digest of each profile in a worker configuration, in order, as the
    installed worker version computes it; raises StartupError for an invalid one."""
    return [profile.digest for profile in _parse_settings(raw).profiles]


def profile_fields(raw: bytes) -> list[dict[str, list[str]] | None]:
    """The field profile of each profile's read mapping in a worker configuration, in
    order, as a routes file states it beside the profile's digest (`fields`); None for a
    profile whose read keeps every field. Raises StartupError for an invalid one."""
    return [
        read.fields.profile.summary() if read is not None and read.fields is not None else None
        for read in (profile.config.read for profile in _parse_settings(raw).profiles)
    ]


def _parse_settings(raw: bytes) -> _Settings:
    try:
        if not 0 < len(raw) <= _CONFIG_BYTES:
            raise ValueError("configuration size")
        document = loads_once(raw.decode("utf-8"))
        if not isinstance(document, dict):
            raise ValueError("configuration object")
        profiles = document.get("profiles")
        if not isinstance(profiles, list) or not 1 <= len(profiles) <= 4096:
            raise ValueError("profile count")
        _known_fields(document.get("read_limits"), ReadLimits)
        for profile in profiles:
            _known_fields(profile, ApprovedProfile)
            source = profile.get("config")
            _known_fields(source, MCPSourceConfig)
            for name, model in (("limits", MCPLimits), ("data_policy", MCPDataPolicy)):
                if name in source:
                    _known_fields(source[name], model)
            for name, mapping in (("read", MCPToolMapping), ("search", MCPSearchMapping)):
                if source.get(name) is not None:
                    _known_fields(source[name], mapping)
            if "authorization" in profile:
                _known_fields(profile["authorization"], Authorization)
        settings = _Settings.model_validate_json(json.dumps(document, allow_nan=False))
        if (
            settings.worker_id.int == 0
            or not visible_ascii(settings.issuer, 255)
            or not https_origin(settings.vault.origin)
        ):
            raise ValueError("invalid worker identity or Vault origin")
        # Loom links a connection the worker wrote through the enrollment route.
        blocks = any(profile.authorization is not None for profile in settings.profiles)
        if blocks and not settings.enrollment:
            raise ValueError("an authorization block needs enrollment")
        digests = set()
        for profile in settings.profiles:
            if (
                settings.read_limits.concurrent * profile.config.limits.max_wire_bytes
                > _MAX_ADMITTED_WIRE_BYTES
            ):
                raise ValueError("worker wire budget exceeded")
            validate_source_config(profile.config)
            digest = profile.digest
            if digest in digests:
                raise ValueError("duplicate profile")
            digests.add(digest)
        return settings
    except (ValueError, TypeError, OverflowError, RecursionError, MCPSourceError):
        raise StartupError("invalid worker configuration") from None


def _read_verifier(path: Path) -> Ed25519PublicKey:
    try:
        pem = read_file(path, 4096).replace(b"\r\n", b"\n").removesuffix(b"\n")
        key = load_pem_public_key(pem)
        if not isinstance(key, Ed25519PublicKey) or pem != key.public_bytes(
            Encoding.PEM, PublicFormat.SubjectPublicKeyInfo
        ).removesuffix(b"\n"):
            raise ValueError("invalid verifier type or encoding")
        return key
    except (OSError, ValueError, UnsupportedAlgorithm):
        raise StartupError("invalid grant verifier file") from None


def _read_enrollment_key(path: Path) -> Ed25519PrivateKey:
    try:
        pem = read_file(path, 4096, secret=True).replace(b"\r\n", b"\n").removesuffix(b"\n")
        key = load_pem_private_key(pem, password=None)
        if not isinstance(key, Ed25519PrivateKey) or pem != key.private_bytes(
            Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
        ).removesuffix(b"\n"):
            raise ValueError("invalid enrollment key type or encoding")
        return key
    except (OSError, TypeError, ValueError, UnsupportedAlgorithm):
        raise StartupError("invalid enrollment key file") from None


def _read_vault_token(path: Path) -> SecretStr:
    try:
        return SecretStr(read_token(path))
    except OSError:
        raise OSError("invalid Vault token file") from None


def _vault_tls(path: Path) -> ssl.SSLContext:
    try:
        return tls_roots(path)
    except (OSError, ValueError):
        raise StartupError("invalid Vault CA file") from None


@dataclass(frozen=True, repr=False)
class AuthorizationSecrets:
    """What the profiles' authorization blocks need from the credentials directory."""

    state_key: bytes
    # The first 16 hexadecimal characters of the key's SHA-256.
    key_id: str
    # Each named client secret, by its file name.
    client_secrets: Mapping[str, SecretStr]


def _authorization_secrets(settings: _Settings) -> AuthorizationSecrets | None:
    """The state key and every client secret a profile names, each read once; None, with
    no file read, when no profile has an authorization block."""
    blocks = [p.authorization for p in settings.profiles if p.authorization is not None]
    if not blocks:
        return None
    try:
        state_key = read_file(_STATE_KEY, _STATE_KEY_MAX_BYTES, secret=True)
    except OSError:
        raise StartupError("invalid state key file") from None
    if len(state_key) < _STATE_KEY_MIN_BYTES:
        raise StartupError("invalid state key file")
    names = sorted({b.client_secret_file for b in blocks if b.client_secret_file is not None})
    try:
        client_secrets = {name: SecretStr(read_token(_STATE_KEY.parent / name)) for name in names}
    except OSError:
        raise StartupError("invalid client secret file") from None
    return AuthorizationSecrets(
        state_key=state_key,
        key_id=hashlib.sha256(state_key).hexdigest()[:16],
        client_secrets=MappingProxyType(client_secrets),
    )


def _application(settings: _Settings) -> Starlette:
    verifier = _read_verifier(_VERIFIER)
    token = partial(_read_vault_token, _VAULT_TOKEN)
    try:
        token()
    except OSError:
        raise StartupError("invalid Vault token file") from None
    signer = _read_enrollment_key(_ENROLLMENT_KEY) if settings.enrollment else None
    if signer is not None and signer.public_key().public_bytes_raw() == verifier.public_bytes_raw():
        raise StartupError("the enrollment key must not be the grant key")
    # Before the store: a worker whose block lacks its key or client secret serves nothing.
    secrets = _authorization_secrets(settings)
    store = VaultCredentialStore(
        origin=settings.vault.origin,
        mount=settings.vault.mount,
        worker_id=settings.worker_id,
        token=token,
        timeout_seconds=settings.vault.timeout_seconds,
        tls=_vault_tls(_VAULT_CA) if settings.vault.custom_ca else None,
    )
    watches = WatchRegistry(settings.read_limits.watch_sessions)
    backend = DirectBackend(store, settings.profiles, watches)
    service = ReadService(
        worker_id=settings.worker_id,
        issuer=settings.issuer,
        verifier=verifier,
        backend=backend,
        limits=settings.read_limits,
    )
    enrollment = (
        EnrollmentService(
            worker_id=settings.worker_id,
            issuer=settings.issuer,
            verifier=verifier,
            signer=signer,
            backend=backend,
        )
        if signer is not None
        else None
    )
    # A block needs enrollment, so a worker with one has the slots its routes share.
    authorization = (
        AuthorizationService(
            worker_id=settings.worker_id,
            issuer=settings.issuer,
            verifier=verifier,
            profiles=settings.profiles,
            store=store,
            state_key=secrets.state_key,
            key_id=secrets.key_id,
            client_secrets=secrets.client_secrets,
            slot=enrollment.slot,
            watches=watches,
        )
        if secrets is not None and enrollment is not None
        else None
    )
    if authorization is not None:
        backend.refresh_with(authorization.refresh)
    app = create_app(service, enrollment, authorization)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await watches.aclose()
            if authorization is not None:
                await authorization.aclose()
            await store.aclose()

    app.router.lifespan_context = lifespan
    return app


@contextmanager
def _listen(path: Path) -> Iterator[socket.socket]:
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise StartupError("worker socket directory must be worker-owned mode 0700")
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            prior = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(prior.st_mode) or prior.st_uid != os.geteuid():
                raise StartupError("worker socket path is occupied")
            path.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            try:
                path.chmod(0o600)
                listener.listen(_BACKLOG)
                listener.setblocking(False)
                yield listener
            finally:
                path.unlink(missing_ok=True)
    finally:
        os.close(directory)


def _server_config(app: Starlette, limits: ReadLimits, *, enrollment: bool) -> uvicorn.Config:
    enrolling = ENROLLMENT_CONCURRENT if enrollment else 0
    return uvicorn.Config(
        app,
        loop="asyncio",
        http="h11",
        ws="none",
        lifespan="on",
        access_log=False,
        log_config=None,
        proxy_headers=False,
        forwarded_allow_ips="",
        server_header=False,
        backlog=_BACKLOG,
        limit_concurrency=limits.concurrent + enrolling + _BACKLOG,
        h11_max_incomplete_event_size=32_768,
        timeout_keep_alive=1,
        timeout_graceful_shutdown=30,
    )


def main() -> None:
    # SDK and HTTP diagnostics can carry upstream replies and document content.
    logging.disable(sys.maxsize)
    os.environ.pop("SSLKEYLOGFILE", None)
    os.umask(0o077)
    try:
        if len(sys.argv) != 1:
            raise StartupError("no arguments are accepted")
        try:
            raw = read_file(_CONFIG, _CONFIG_BYTES)
        except OSError:
            raise StartupError("invalid worker configuration file") from None
        settings = _parse_settings(raw)
        app = _application(settings)
        with _listen(_SOCKET) as listener:
            server = uvicorn.Server(
                _server_config(app, settings.read_limits, enrollment=settings.enrollment)
            )
            server.run(sockets=[listener])
            if not server.started:
                raise StartupError("worker listener did not start")
    except StartupError as error:
        raise SystemExit(f"loom-source-worker: {error}") from None
    except Exception:  # noqa: BLE001 — dependency errors can expose configuration or request data
        raise SystemExit("loom-source-worker: worker startup or listener failed") from None


if __name__ == "__main__":
    main()
