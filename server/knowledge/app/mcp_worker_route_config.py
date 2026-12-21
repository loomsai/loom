"""Load the operator-managed allowlist for remote source workers."""

from __future__ import annotations

import ssl
from pathlib import Path
from typing import Annotated
from uuid import UUID

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key, load_pem_public_key
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from server.knowledge.app.mcp_worker_routes import ProfileFields, WorkerProfile, WorkerRoute
from server.knowledge.domain.mcp_worker_source import WorkerMode

# not a setting: bounds input to the routes file parser, which holds up to 4,096 profiles
# and may state each one's field profile
_MAX_CONFIG_BYTES = 4_194_304
_MAX_KEY_BYTES = 8192  # not a setting: bounds input to the signing key parser
_MAX_ERROR_LOCATIONS = 5  # not a setting: bounds the startup error message
_Org = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


# A path of a worker's field profile, and a redaction: `<path>: domain|mask|drop`.
_KeptPath = Annotated[str, StringConstraints(min_length=1, max_length=1100)]
_Redaction = Annotated[str, StringConstraints(min_length=1, max_length=1110)]


class _FieldsFile(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    keep: Annotated[list[_KeptPath], Field(min_length=1, max_length=500)]
    redact: Annotated[list[_Redaction], Field(max_length=500)] = []


class _ProfileFile(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    digest: _Digest
    modes: Annotated[list[WorkerMode], Field(min_length=1, max_length=3)]
    team_access: bool = False
    # The operator's statement that the worker's profile carries an authorization block.
    person_authorization: bool = False
    # The operator's statement of the profile's field profile, as the worker's
    # `profile_fields` prints it: shown to an administrator, never enforced here.
    fields: _FieldsFile | None = None


_Profiles = Annotated[list[_ProfileFile], Field(min_length=1, max_length=4096)]


class _WorkerFile(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    worker_id: UUID
    origin: Annotated[str, StringConstraints(min_length=1, max_length=2048)]
    issuer: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    trust_ca_file: Path
    client_certificate_file: Path
    client_key_file: Path
    grant_key_file: Path
    enrollment_verifier_file: Path | None = None
    profiles: Annotated[dict[_Org, _Profiles], Field(min_length=1, max_length=256)]
    max_live_requests: Annotated[int, Field(ge=1, le=64)] = 8

    @model_validator(mode="after")
    def _person_authorization_enrolls(self) -> _WorkerFile:
        # An account a person authorizes is linked through the worker's enrollment.
        if self.enrollment_verifier_file is None and any(
            profile.person_authorization
            for profiles in self.profiles.values()
            for profile in profiles
        ):
            raise ValueError("person_authorization needs enrollment_verifier_file")
        return self


class _RoutesFile(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, strict=True)

    version: Annotated[int, Field(ge=1, le=1)]
    workers: Annotated[list[_WorkerFile], Field(max_length=256)]


def _read_file(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("invalid source worker file size")
    return data


def _grant_key(path: Path) -> Ed25519PrivateKey:
    key = load_pem_private_key(_read_file(path, _MAX_KEY_BYTES), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("invalid source worker key type")
    return key


def _verifier(path: Path) -> Ed25519PublicKey:
    key = load_pem_public_key(_read_file(path, _MAX_KEY_BYTES))
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("invalid source worker key type")
    return key


def _build(root: Path, worker: _WorkerFile) -> WorkerRoute:
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_verify_locations(cafile=root / worker.trust_ca_file)
    tls.load_cert_chain(
        root / worker.client_certificate_file, root / worker.client_key_file, password=lambda: b""
    )
    enrollment = (
        _verifier(root / worker.enrollment_verifier_file)
        if worker.enrollment_verifier_file is not None
        else None
    )
    return WorkerRoute(
        worker.worker_id,
        worker.origin,
        tls,
        worker.issuer,
        _grant_key(root / worker.grant_key_file),
        tuple(
            WorkerProfile(
                org,
                profile.digest,
                frozenset(profile.modes),
                profile.team_access,
                profile.person_authorization,
                ProfileFields(tuple(profile.fields.keep), tuple(profile.fields.redact))
                if profile.fields is not None
                else None,
            )
            for org, profiles in worker.profiles.items()
            for profile in profiles
        ),
        worker.max_live_requests,
        enrollment,
    )


def _location(loc: tuple[int | str, ...]) -> str:
    """The key path a startup error names: a profile's org key as `[org]`, and under a
    profile's `fields` only the object that holds the key, `fields`, `fields.keep` or
    `fields.redact`, since a key there may be a record path pasted with a token in it."""
    parts = [str(part) for part in loc]
    for i in range(len(parts) - 1):
        if parts[i] == "profiles" and isinstance(loc[i + 1], str):
            parts[i + 1] = "[org]"
        elif parts[i] == "fields":
            parts = parts[: i + 2 if parts[i + 1] in ("keep", "redact") else i + 1]
            break
    return ".".join(part for part in parts if part != "[key]") or "(file)"


def load_worker_routes(path: Path) -> tuple[WorkerRoute, ...]:
    try:
        config = _RoutesFile.model_validate_json(_read_file(path, _MAX_CONFIG_BYTES))
        return tuple(_build(path.parent, worker) for worker in config.workers)
    except ValidationError as error:
        # Locations only: a value in the file may be a credential pasted by mistake, and
        # a profile's org key is a value too.
        locations = [
            _location(item["loc"]) for item in error.errors(include_input=False, include_url=False)
        ]
        raise ValueError(
            f"invalid source worker route configuration in {path} at "
            + ", ".join(locations[:_MAX_ERROR_LOCATIONS])
        ) from None
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        raise ValueError(f"invalid source worker route configuration in {path}") from None
