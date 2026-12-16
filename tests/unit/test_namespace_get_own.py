"""`namespace.get` answers whether the namespace is the caller's own, when its recording
switch last changed, whether anybody ever set it, and whether a "My coding agent" token
would be own there."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth import own_namespace
from server.auth.jwt import AuthInfo
from server.auth.service_accounts import SACreator
from server.core.ch import sequential_reads_active
from server.identity.api.models import NamespaceGetInput, NamespaceRegisterInput
from server.identity.app import namespace as ns_handler
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.api.models_anchors import DocumentRulesOut
from server.knowledge.api.models_conversations import ConversationSetLoggingInput
from server.knowledge.store import document_rules as rules_store
from server.observability.audit import input_subject
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as
from tests.unit.test_namespace_get_classification import _row

ORG = "acme"
ANA = "ana@example.com"
NS = "personal-ana"


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)


def _ana() -> AuthInfo:
    return AuthInfo(
        subject=ANA,
        org=ORG,
        namespaces=(NS,),
        roles=(),
        is_service_account=False,
        session_id="s-1",
        first_party=True,
    )


class _CH:
    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        return self.row


async def _get(
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth: AuthInfo,
    rule_reads: list[bool] | None = None,
    recording: bool = False,
    set_at: int = 0,
    ever_set: bool | Exception = False,
    active: bool = True,
) -> tuple[Any, list[str]]:
    row = _row("standard") | {
        "namespace": NS,
        "owner_email": ANA,
        "active": active,
        "conversation_logging_enabled": recording,
        "conversation_logging_set_at": set_at,
    }
    monkeypatch.setattr(ns_handler, "get_client", lambda: _CH(row))

    async def none(*_a: Any, **_kw: Any) -> Any:
        return {} if _a and isinstance(_a[-1], list) else []

    monkeypatch.setattr("server.memory.app.namespace_types.list_type_configs", none)
    monkeypatch.setattr(ns_handler.namespace_guides, "summaries", none)

    async def no_rules(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        if rule_reads is not None:
            rule_reads.append(sequential_reads_active())
        return {}

    monkeypatch.setattr(rules_store, "read", no_rules)
    audits: list[str] = []

    async def logging_ever_set(org: str, namespace: str, **_: Any) -> bool:
        audits.append(namespace)
        if isinstance(ever_set, Exception):
            raise ever_set
        return ever_set

    monkeypatch.setattr(namespaces_repo, "logging_ever_set", logging_ever_set)
    with acting_as(auth):
        out = await ns_handler.handle_namespace_get(NamespaceGetInput(org=ORG, namespace=NS))
    return out, audits


@pytest.mark.asyncio
async def test_own_namespace_never_set(monkeypatch: pytest.MonkeyPatch) -> None:
    out, audits = await _get(monkeypatch, auth=_ana())
    assert (out.own, out.logging_never_set, out.own_with_personal_token) == (True, True, False)
    assert out.conversation_logging_set_at == 0


@pytest.mark.asyncio
async def test_the_rules_are_read_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A change that replaces the whole prefix list (the dashboard's Apply to child
    collections and Protect every document) is built on these rules: a read that missed a
    prefix set a moment ago on another replica would drop it."""
    reads: list[bool] = []
    out, _ = await _get(monkeypatch, auth=_ana(), rule_reads=reads)
    assert reads == [True] and out.document_rules == DocumentRulesOut(namespace=NS)


@pytest.mark.asyncio
async def test_audited_turn_off_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn-off the previous build served, or one made before the change time was
    stored, leaves `set_at` at 0 but an audit row."""
    out, audits = await _get(monkeypatch, auth=_ana(), ever_set=True)
    assert out.own is True and out.logging_never_set is False


@pytest.mark.asyncio
async def test_a_stored_change_time_reads_no_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    out, audits = await _get(monkeypatch, auth=_ana(), set_at=1_800_000_000_000)
    assert out.conversation_logging_set_at == 1_800_000_000_000
    assert out.logging_never_set is False and audits == []
    out, audits = await _get(monkeypatch, auth=_ana(), recording=True)
    assert out.logging_never_set is False and audits == []


@pytest.mark.asyncio
async def test_audit_unreadable_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    out, audits = await _get(monkeypatch, auth=_ana(), ever_set=RuntimeError("down"))
    assert out.own is True and out.logging_never_set is False


@pytest.mark.asyncio
async def test_soft_deleted_namespace_is_nobodys_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """`conversation.set_logging` refuses a writer in a soft-deleted namespace, so the get
    answers it as not own and never as "never set", which would have the plugin ask at
    every session start."""
    out, audits = await _get(monkeypatch, auth=_ana(), active=False)
    assert (out.own, out.logging_never_set, out.own_with_personal_token) == (False, False, False)
    assert audits == []


@pytest.mark.asyncio
async def test_own_with_personal_token(monkeypatch: pytest.MonkeyPatch) -> None:
    async def creator(org: str, subject: str, **_: Any) -> SACreator:
        return SACreator(subject=ANA, inherits=True)

    monkeypatch.setattr(own_namespace, "read_sa_creator", creator)
    standard = AuthInfo(
        subject="sa:ana-ci", org=ORG, namespaces=(NS,), roles=(), is_service_account=True
    )
    out, audits = await _get(monkeypatch, auth=standard)
    assert (out.own, out.own_with_personal_token, out.logging_never_set) == (False, True, False)
    assert audits == []
    # The person herself is own, so the personal-token hint is false.
    out, audits = await _get(monkeypatch, auth=_ana())
    assert (out.own, out.own_with_personal_token) == (True, False)


def _audit(event: str, subject: dict[str, Any], namespace: str = NS) -> str:
    return (
        "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject) VALUES"
        f" ('{event}', '{ORG}', '{namespace}', 'human:{ANA}', '{json.dumps(subject)}')"
    )


def _register(flag: bool | None) -> dict[str, Any]:
    return input_subject(
        NamespaceRegisterInput(
            org=ORG, namespace=NS, owner_email=ANA, conversation_logging_enabled=flag
        )
    )


@pytest.mark.asyncio
@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
@pytest.mark.parametrize(
    ("rows", "ever_set"),
    [
        ([], False),
        ([_audit("namespace.register", _register(None))], False),  # a settings save
        ([_audit("namespace.register", _register(False))], True),
        ([_audit("namespace.register", _register(True))], True),
        (
            [
                _audit(
                    "conversation.set_logging",
                    input_subject(
                        ConversationSetLoggingInput(org=ORG, namespace=NS, enabled=False)
                    ),
                )
            ],
            True,
        ),
        ([_audit("namespace.register", _register(False), namespace="other")], False),
    ],
)
async def test_register_turn_off_is_set(rows: list[str], ever_set: bool) -> None:
    ch = LocalCH(ddl("audit_log"), *rows)
    assert await namespaces_repo.logging_ever_set(ORG, NS, ch=ch) is ever_set
