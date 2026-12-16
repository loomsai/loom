"""The namespaces a read names, each gated as a read: `readable_subset` leaves out a name
the caller may not read, or whose check could not run, where `readable_namespaces`
refuses the call."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.knowledge.app import readable

READABLE = {"team", "ops", "personal-u"}


class _Unverified(PermissionError):
    unverified = True


@pytest.fixture(autouse=True)
def _grants(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    checked: list[str] = []

    async def check_authorized(auth: Any, role: Any, *, org: str, namespace: str) -> None:
        checked.append(namespace)
        if namespace == "flaky":
            raise _Unverified("the grants could not be read")
        if namespace == "unnamed":
            raise IdentityIncompleteError("the token names no namespace for this read")
        if namespace not in READABLE:
            raise PermissionError(f"no read on {namespace}")

    def personal_namespace(auth: Any, org: str, name: str) -> str:
        return "personal-u" if name == "@me" else name

    monkeypatch.setattr(readable.authz, "check_authorized", check_authorized)
    monkeypatch.setattr(readable, "personal_namespace", personal_namespace)
    return checked


@pytest.mark.asyncio
async def test_a_readable_name_is_kept_and_the_others_left_out(_grants: list[str]) -> None:
    names = ["ops", "secret", "flaky", "@me"]
    assert await readable.readable_subset("o", "team", names) == ["team", "ops", "personal-u"]
    assert _grants == ["ops", "secret", "flaky", "personal-u"]


@pytest.mark.asyncio
async def test_repeats_and_the_calls_own_namespace_are_dropped(_grants: list[str]) -> None:
    out = await readable.readable_subset("o", "team", ["team", "ops", "ops", "@me", "@me"])
    assert out == ["team", "ops", "personal-u"]
    assert _grants == ["ops", "personal-u"], "one check per name"


@pytest.mark.asyncio
async def test_a_personal_alias_the_caller_has_none_of_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_personal(auth: Any, org: str, name: str) -> str:
        if name == "@me":
            raise ValueError("'@me' names an end user's personal collection")
        return name

    monkeypatch.setattr(readable, "personal_namespace", no_personal)
    assert await readable.readable_subset("o", "team", ["@me", "ops"]) == ["team", "ops"]


@pytest.mark.asyncio
async def test_readable_namespaces_still_refuses_the_first_unreadable_name() -> None:
    assert await readable.readable_namespaces("o", "team", ["ops"]) == ["team", "ops"]
    with pytest.raises(AuthInsufficientError, match="secret"):
        await readable.readable_namespaces("o", "team", ["ops", "secret", "flaky"])


@pytest.mark.asyncio
async def test_a_name_whose_check_finds_the_identity_incomplete_is_left_out() -> None:
    assert await readable.readable_subset("o", "team", ["unnamed", "ops"]) == ["team", "ops"]


@pytest.mark.asyncio
async def test_readable_namespaces_still_raises_an_incomplete_identity() -> None:
    with pytest.raises(IdentityIncompleteError):
        await readable.readable_namespaces("o", "team", ["ops", "unnamed"])
