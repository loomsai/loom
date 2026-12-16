"""Stable document addresses for opaque selected identities; no fetching or authority."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, ConfigDict, Field

from server.core.input_bounds import ClosedModel
from server.knowledge.domain.sources import mirror_uri

_RESOURCE_ADDRESS = "mcp-resource:"
_DIGEST_CHARS = frozenset("0123456789abcdef")


def has_control(value: str) -> bool:
    """Whether `value` holds a control character (category Cc: C0, DEL or C1)."""
    return any(unicodedata.category(char) == "Cc" for char in value)


def _identifier(value: str) -> str:
    if not value.strip() or len(value.encode("utf-8")) > 2048 or has_control(value):
        raise ValueError("invalid resource identifier")
    return value


class ResourceIdentity(ClosedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    type: Literal["resource"]
    id: Annotated[str, Field(min_length=1, max_length=2048), AfterValidator(_identifier)]


def selection_sha256(resources: tuple[ResourceIdentity, ...]) -> str:
    """Hash ordered exact resource IDs without URL or Unicode normalization."""
    payload = json.dumps(
        [resource.id for resource in resources], ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class MCPIdentityError(ValueError):
    """Invalid identity input is never included in the public error."""

    def __init__(self) -> None:
        super().__init__("MCP_RESOURCE_IDENTITY_INVALID")


def resource_digest(resource_id: str) -> str:
    """Hash exact UTF-8 identity bytes, without interpreting URLs or normalizing text."""
    try:
        identity = ResourceIdentity(type="resource", id=resource_id)
        return hashlib.sha256(identity.id.encode("utf-8")).hexdigest()
    except (ValueError, TypeError, UnicodeError):
        raise MCPIdentityError() from None


def resource_uri(source_id: str, resource_id: str) -> str:
    """Use the existing source-copy suffix; the source registration binds the account.

    A connection reconfiguration must allocate a new source ID. This address grants
    no read access and is never an outbound fetch target or an upstream citation.
    """
    return mirror_uri(_RESOURCE_ADDRESS + resource_digest(resource_id), source_id)


def resource_address(source_uri: str) -> tuple[str, str] | None:
    """The source ID and resource digest of a `source_uri` in the form `resource_uri`
    writes, or None for any other address. A member may write a document at such an
    address too, so the row's actor still decides whether it is a worker's copy."""
    address, hash_sign, source_id = source_uri.rpartition("#")
    digest = address.removeprefix(_RESOURCE_ADDRESS)
    if not hash_sign or digest == address or len(digest) != 64 or not set(digest) <= _DIGEST_CHARS:
        return None
    try:
        if str(UUID(source_id)) != source_id:
            return None
    except ValueError:
        return None
    return source_id, digest
