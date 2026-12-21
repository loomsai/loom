"""The org-wide person preview's bound: S0 reads the requester's view of the org, one row
past `erasure_preview_org_max_namespaces`, and more rows refuse the preview without naming
or counting a namespace. CH-free."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, ValidationError
from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
from server.erasure.app import speaker_preview as sp
from server.erasure.app.speaker_authz import OrgWideView
from server.knowledge.app import speaker_documents as docs
from server.operations.base import Role
from server.settings import settings

ORG = "acme"
ORG_ADMIN = AuthInfo(
    subject="dana", org=ORG, namespaces=("*",), roles=(Role.ORG_ADMIN,), is_service_account=False
)
_VIEW = " AND NOT has({ns_hidden:Array(String)}, namespace)"


class Org:
    """The fake org: its discussion namespaces, those hidden from the requester, and
    every S0 read."""

    def __init__(self, namespaces: list[str], hidden: list[str] | None = None) -> None:
        self.namespaces = namespaces
        self.hidden = hidden or []
        self.accessible = True
        self.s0: list[tuple[str, dict[str, Any], int]] = []


@pytest.fixture
def org(monkeypatch: pytest.MonkeyPatch) -> Org:
    o = Org([])

    async def every_namespace_scope(org: str) -> auth_context.OrgScopeFilter:
        return auth_context.OrgScopeFilter(
            accessible=o.accessible,
            where=_VIEW,
            params={"ns_hidden": list(o.hidden)},
            hidden=tuple(o.hidden),
        )

    async def discussion_namespaces(
        org: str, *, limit: int, where: str = "", params: Any = None
    ) -> list[str]:
        o.s0.append((where, dict(params or {}), limit))
        hidden = set((params or {}).get("ns_hidden") or ())
        return sorted(ns for ns in o.namespaces if ns not in hidden)[:limit]

    async def view(auth: AuthInfo, org: str, **_: Any) -> OrgWideView:
        return OrgWideView(frozenset(o.hidden), None)

    monkeypatch.setattr(auth_context, "every_namespace_scope", every_namespace_scope)
    monkeypatch.setattr(docs, "discussion_namespaces", discussion_namespaces)
    monkeypatch.setattr(sp, "org_wide_view", view)
    monkeypatch.setattr(authz, "org_wide_admin", lambda auth, org: True)
    monkeypatch.setattr(settings, "erasure_preview_org_max_namespaces", 10_000)
    return o


def _star() -> ErasureSpeakerPreviewInput:
    return ErasureSpeakerPreviewInput(
        org=ORG, namespaces=["*"], identifiers={"emails": ["ana@example.com"]}
    )


def _names(n: int) -> list[str]:
    return [f"ns{i:05d}" for i in range(n)]


async def test_s0_reads_the_requesters_view_one_row_past_the_setting(org: Org) -> None:
    org.namespaces, org.hidden = _names(3), ["ns00001"]
    searched, rest = (await sp._authorized_namespaces(_star(), ORG_ADMIN)).split()
    assert (searched, rest) == (["ns00000", "ns00002"], [])
    assert org.s0 == [(_VIEW, {"ns_hidden": ["ns00001"]}, 10_001)]


async def test_past_the_setting_the_preview_is_refused_naming_and_counting_none(
    org: Org,
) -> None:
    org.namespaces = _names(10_001)
    with pytest.raises(ValidationError) as e:
        await sp._authorized_namespaces(_star(), ORG_ADMIN)
    assert e.value.extra == {"reason": "preview_org_too_large"}
    text = str(e.value)
    assert "erasure_preview_org_max_namespaces" in text
    assert "ns0" not in text and "10,001" not in text and "10001" not in text


async def test_namespaces_hidden_from_the_requester_are_not_counted(org: Org) -> None:
    org.namespaces = _names(10_005)
    org.hidden = _names(10_005)[:5]
    searched, rest = (await sp._authorized_namespaces(_star(), ORG_ADMIN)).split()
    assert len(searched) + len(rest) == 10_000
    assert not set(org.hidden) & {*searched, *rest}


async def test_a_raised_setting_serves_the_org_500_searched_and_the_rest_unchecked(
    org: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    org.namespaces = _names(10_001)
    monkeypatch.setattr(settings, "erasure_preview_org_max_namespaces", 20_000)
    searched, rest = (await sp._authorized_namespaces(_star(), ORG_ADMIN)).split()
    assert searched == _names(500)
    assert rest == _names(10_001)[500:]
    assert org.s0[-1][2] == 20_001


async def test_an_unreadable_classification_refuses_before_s0(org: Org) -> None:
    org.namespaces, org.accessible = _names(3), False
    with pytest.raises(AuthInsufficientError, match="namespace classification unavailable"):
        await sp._authorized_namespaces(_star(), ORG_ADMIN)
    assert org.s0 == []


def test_the_setting_is_bounded_and_defaults_above_the_floor() -> None:
    field = type(settings).model_fields["erasure_preview_org_max_namespaces"]
    assert field.default == 100_000
    bounds = {type(m).__name__: m for m in field.metadata}
    assert bounds["Ge"].ge == 10_000
    assert bounds["Le"].le == 1_000_000
