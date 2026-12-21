"""A namespace's archive (docs/features/knowledge.md, Archived sources): the date it is
archived from, the namespaces that replace it and the factor a search's `down_rank`
multiplies its hits by. `namespace.register` and `collection.settings_set` set them;
`namespace.get`, `collection.list` and a search's labels serve them. Archiving stops no
sync and hides no hit.

An older build's `namespace.register` builds the registry row field by field and writes
it without the columns, which resets them, so a write that sets one waits for every live
replica to run their migration (`admit`). A stored replacement list is served only as far
as the reader reaches it."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any, Final

from pydantic import BaseModel

from server.auth import authz, machines
from server.core.errors import ValidationError
from server.core.naming import fits_namespace
from server.core.numbers import float32, float32_shown
from server.identity.store import namespaces as namespaces_repo
from server.operations.base import Role

LIFECYCLE_MIGRATION: Final = 304  # the migration that adds the namespace's lifecycle columns
FIELDS: Final = ("archived_on", "preferred_namespaces", "archived_down_rank_factor")
# Whether the caller reaches a namespace (`reach_of`).
Reach = Callable[[str], Awaitable[bool]]


def patch_of(request: BaseModel) -> dict[str, Any]:
    """The lifecycle columns the fields `request` set change, as the columns store them:
    a replacement list without repeats, a factor as Float32 holds it. A list sent null
    keeps the stored one, so it is no change."""
    patch: dict[str, Any] = {
        f: getattr(request, f) for f in FIELDS if f in request.model_fields_set
    }
    if "preferred_namespaces" in patch:
        names = patch["preferred_namespaces"]
        if names is None:
            del patch["preferred_namespaces"]
        else:
            patch["preferred_namespaces"] = list(dict.fromkeys(names))
    factor = patch.get("archived_down_rank_factor")
    if factor is not None:
        patch["archived_down_rank_factor"] = float32(factor)
    return patch


async def admit(namespace: str, patch: Mapping[str, Any], ch: Any) -> None:
    """Refuse a write of `patch` to `namespace`'s lifecycle columns: 422 for a
    replacement that is the namespace itself or no namespace name, 503
    `rollout_incomplete` until every live replica runs LIFECYCLE_MIGRATION (an unread
    fleet refuses). Nothing is read for a write that sets none."""
    if not any(f in patch for f in FIELDS):
        return
    for name in patch.get("preferred_namespaces") or ():
        if name == namespace:
            raise ValidationError("preferred_namespaces names this namespace itself.")
        if not fits_namespace(name):
            raise ValidationError(f"preferred_namespaces entry {name!r} is not a namespace name.")
    await machines.require_fleet(ch, LIFECYCLE_MIGRATION)


def stored(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """A registry row's lifecycle columns as a write carries them forward."""
    held = row or {}
    return {
        "archived_on": held.get("archived_on"),
        "preferred_namespaces": list(held.get("preferred_namespaces") or []),
        "archived_down_rank_factor": held.get("archived_down_rank_factor"),
    }


async def reaches(org: str, namespace: str, reached: dict[str, bool]) -> bool:
    """Whether the caller reaches `namespace` as a viewer, kept in `reached` for the rest
    of the request: a refusal that could not be verified counts as unreachable, since a
    replacement left out leaves the answer whole."""
    if namespace not in reached:
        reached[namespace] = await authz.row_reach(org, namespace, Role.VIEWER) is True
    return reached[namespace]


def reach_of(org: str) -> Reach:
    """The caller's reach of `org`'s namespaces, each asked once (`reaches`)."""
    return functools.partial(reaches, org, reached={})


def _home(ref: str) -> str:
    """The namespace of a replacement: a namespace by its name, a source as
    `namespace/name`."""
    return ref.partition("/")[0]


async def reached(refs: Iterable[str], reach: Reach) -> frozenset[str]:
    """The namespaces of the replacements `refs` that `reach` admits, each distinct one
    asked once and all at once."""
    names = list(dict.fromkeys(map(_home, refs)))
    answers = await asyncio.gather(*map(reach, names))
    return frozenset(name for name, ok in zip(names, answers, strict=True) if ok)


def served_of(refs: Iterable[str], reachable: frozenset[str]) -> list[str]:
    """The replacements of `refs` whose namespace is in `reachable`, in order."""
    return [ref for ref in refs if _home(ref) in reachable]


async def served_preferred(refs: Iterable[str], reach: Reach) -> list[str]:
    """The replacements of `refs` the caller reaches, in order, each kept where `reach`
    admits its namespace."""
    refs = list(refs)
    return served_of(refs, await reached(refs, reach))


async def served_rows(org: str, namespaces: Sequence[str]) -> dict[str, dict[str, Any]]:
    """{namespace: its lifecycle as the caller is served it} of each of `namespaces` with
    a registry row: the replacements filtered by reach, the factor as it was set."""
    rows = await namespaces_repo.lifecycle_rows(org, namespaces)
    held = {name: stored(row) for name, row in rows.items()}
    every = (ref for h in held.values() for ref in h["preferred_namespaces"])
    reachable = await reached(every, reach_of(org))
    return {
        name: {
            "archived_on": h["archived_on"],
            "preferred_namespaces": served_of(h["preferred_namespaces"], reachable),
            "archived_down_rank_factor": float32_shown(h["archived_down_rank_factor"]),
        }
        for name, h in held.items()
    }


async def lifecycle_rows(org: str, namespaces: Sequence[str]) -> dict[str, dict[str, Any]]:
    """{namespace: its lifecycle columns} of each of `namespaces` with a registry row."""
    return await namespaces_repo.lifecycle_rows(org, namespaces)
