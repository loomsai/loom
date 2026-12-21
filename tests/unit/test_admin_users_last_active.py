"""admin.users reads each account's last activity from the audit log under either form its
actor takes: the bare subject some events write, and the `human:` or `process:` actor a
memory write records (`trust.actor_for`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.operations.base import Role

_AUDIT = [
    {"actor": "ann", "last_active": datetime(2026, 9, 1)},
    {"actor": "human:ann", "last_active": datetime(2026, 9, 3)},
    {"actor": "process:sa:ci-bot", "last_active": datetime(2026, 9, 2)},
    # A pipeline's own actor names no principal.
    {"actor": "process:curator", "last_active": datetime(2026, 9, 4)},
]


class _CH:
    """ann and the service account `sa:ci-bot` own a namespace each; the audit read answers
    the rows whose actor the statement names, one per actor."""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        params = params or {}
        if "loom.audit_log" in sql:
            named = {v for p in params.values() if isinstance(p, list) for v in p}
            return [{**r, "subject": r["actor"]} for r in _AUDIT if r["actor"] in named]
        if "uniqExact" in sql:
            return [{"n": 2}]
        if "SELECT DISTINCT subject" in sql:
            return [{"subject": "ann"}, {"subject": "sa:ci-bot"}]
        if "UNION ALL" in sql:
            return [
                {
                    "subject": s,
                    "namespace": s.replace(":", "-"),
                    "role": "admin",
                    "granted_at": None,
                    "pending_role": "",
                    "is_owner": 1,
                }
                for s in ("ann", "sa:ci-bot")
            ]
        return []


async def test_last_active_reads_the_actor_a_memory_write_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from server.core import org_admins
    from server.identity.api.models_admin_users import AdminUsersInput
    from server.identity.app import admin_users as h

    monkeypatch.setattr(h, "get_client", lambda: _CH())
    monkeypatch.setattr(org_admins, "admins", AsyncMock(return_value=set()))
    set_current_auth(
        AuthInfo(
            subject="a",
            org="o",
            namespaces=("*",),
            roles=(Role.ORG_ADMIN,),
            is_service_account=False,
        )
    )
    try:
        out = await h.handle_admin_users(AdminUsersInput(org="o", include_service_accounts=True))
    finally:
        set_current_auth(None)
    assert {u.subject: u.last_active for u in out.users} == {
        "ann": datetime(2026, 9, 3),
        "sa:ci-bot": datetime(2026, 9, 2),
    }
