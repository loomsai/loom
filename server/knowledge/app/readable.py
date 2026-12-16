"""The namespaces a read covers: its own and the ones it names, each checked as a read."""

from __future__ import annotations

from server.auth import authz
from server.auth.context import current_auth
from server.auth.gateway import personal_namespace
from server.core.errors import AuthInsufficientError, IdentityIncompleteError, ValidationError
from server.operations.base import Role


async def readable_namespaces(org: str, namespace: str, names: list[str]) -> list[str]:
    """`namespace` (the transport gated it) and `names`, each gated as a read of
    its own (`@me` is the end user's personal collection): AuthInsufficientError
    for the first the caller may not read."""
    return await _gated(org, namespace, names, strict=True)


async def readable_subset(org: str, namespace: str, names: list[str]) -> list[str]:
    """`namespace` (the transport gated it) and the `names` the caller may read, each
    gated as a read of its own (`@me` is the end user's personal collection). A name the
    caller may not read, or whose check could not run, is left out, never refused, so one
    stale name does not fail a read of the others."""
    return await _gated(org, namespace, names, strict=False)


async def _gated(org: str, namespace: str, names: list[str], *, strict: bool) -> list[str]:
    """`namespace`, then each of `names` once, in order, gated as a read. `strict` raises
    for the first one the caller may not read; otherwise it is left out."""
    auth = current_auth()
    out = [namespace]
    for name in names:
        try:
            resolved = personal_namespace(auth, org, name)
        except ValueError as e:
            if strict:
                raise ValidationError(str(e)) from e
            continue
        if resolved in out:
            continue
        try:
            await authz.check_authorized(auth, Role.VIEWER, org=org, namespace=resolved)
        except PermissionError as e:  # refused, or unverifiable (`e.unverified`)
            if strict:
                raise AuthInsufficientError(str(e)) from e
            continue
        except IdentityIncompleteError:
            if strict:
                raise
            continue
        out.append(resolved)
    return out
