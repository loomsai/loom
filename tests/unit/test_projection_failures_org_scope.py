"""The projection-failure ops read and change only namespaces in the caller's org scope.

`ops.projection_failures.*` skip the transport's namespace gate (an admin lists a whole
org), so the handlers narrow every statement by `resolve_org_scope`: a restricted
namespace the caller holds no grant and claim for stays out, for org and platform
admins too (docs/architecture/security.md, restricted namespaces). CH-free, but for the
case that runs the resolving mutation on the `clickhouse` binary.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH


@pytest.fixture
def org_admin_with_hidden(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    import server.auth.context as ctx

    admin = AuthInfo(
        subject="ops",
        org="dev",
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )
    monkeypatch.setattr(ctx, "current_auth", lambda: admin)

    async def hidden(org: str) -> list[str]:
        return ["restricted-ns"]

    async def readable_collections(
        org: str, column: str = "namespace"
    ) -> tuple[str, dict[str, Any]]:
        return " AND (NOT startsWith(namespace, {col_prefix:String}))", {"col_prefix": "col-"}

    async def plain(org: str, ns: str) -> bool:
        return ns == "restricted-ns"

    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", hidden)
    monkeypatch.setattr(ctx, "collection_clause", readable_collections)
    monkeypatch.setattr("server.auth.authz.may_be_restricted", plain)
    return (
        RecordingCH()
        # the gate reads the admin's grants for the namespace its claim names
        .on("FROM loom.namespace_grants", [])
        .on("FROM loom.memory_projection_failures", [])
        .install(monkeypatch, "server.memory.app.projection_failures")
    )


def _excludes_restricted(sql: str, params: dict[str, Any]) -> bool:
    """The statement leaves out the hidden restricted namespace and the collections the
    caller cannot read."""
    return (
        "namespace NOT IN {ns_hidden:Array(String)}" in sql
        and params["ns_hidden"] == ["restricted-ns"]
        and "startsWith(namespace, {col_prefix:String})" in sql
        and params["col_prefix"] == "col-"
    )


@pytest.mark.asyncio
async def test_list_leaves_out_a_restricted_namespace(org_admin_with_hidden: RecordingCH) -> None:
    from server.insights.api.models_ops import ProjectionFailureListInput
    from server.insights.app.ops import handle_projection_failures_list

    await handle_projection_failures_list(
        ProjectionFailureListInput(org="dev", namespace="restricted-ns")
    )
    ((sql, params),) = [
        (c.sql, c.params) for c in org_admin_with_hidden.statements("memory_projection_failures")
    ]
    assert _excludes_restricted(sql, params)
    assert params["ns"] == "restricted-ns"


@pytest.mark.asyncio
async def test_retry_reads_only_the_scope(org_admin_with_hidden: RecordingCH) -> None:
    from server.insights.api.models_ops import ProjectionFailureRetryInput
    from server.insights.app.ops import handle_projection_failures_retry

    out = await handle_projection_failures_retry(ProjectionFailureRetryInput(org="dev"))
    assert out.results == []
    ((sql, params),) = [
        (c.sql, c.params) for c in org_admin_with_hidden.statements("memory_projection_failures")
    ]
    assert _excludes_restricted(sql, params)


_READABLE = "7d1b0c52-0000-4000-8000-000000000001"
_HIDDEN = "7d1b0c52-0000-4000-8000-000000000002"


@pytest.mark.asyncio
async def test_resolve_reads_inside_the_scope_and_marks_by_id(
    monkeypatch: pytest.MonkeyPatch, org_admin_with_hidden: RecordingCH
) -> None:
    """The scope narrows a read of the named failures, sent with sequential consistency:
    a failure another replica recorded a moment ago is marked too. The mutation names the
    orgs and the ids that read answered, and no term of the scope, and is sent after the
    sequential scope of the read has ended."""
    from server.core.ch import sequential_reads_active
    from server.insights.api.models_ops import ProjectionFailureResolveInput
    from server.insights.app.ops import handle_projection_failures_resolve

    # the read and the mutation, each with whether a sequential scope was active as it was sent
    sequential: list[tuple[str, bool]] = []

    def active(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        sequential.append(("read", sequential_reads_active()))
        return [{"failure_id": _READABLE}]

    class _ScopeNotingCH(RecordingCH):
        async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
            sequential.append(("mutation", sequential_reads_active()))
            await super().execute(sql, params, **kw)

    ch = (
        _ScopeNotingCH()
        .on("FROM loom.namespace_grants", [])
        .on("FROM loom.memory_projection_failures", active)
        .install(monkeypatch, "server.memory.app.projection_failures")
    )
    out = await handle_projection_failures_resolve(
        ProjectionFailureResolveInput(org="dev", failure_ids=[_READABLE, _HIDDEN])
    )
    (mutation,) = ch.statements("memory_projection_failures", kind="execute")
    assert mutation.sql.lstrip().startswith("ALTER TABLE loom.memory_projection_failures")
    assert set(mutation.params) == {"orgs", "failure_ids", "at"}
    assert (mutation.params["orgs"], mutation.params["failure_ids"]) == (["dev"], [_READABLE])
    assert "namespace" not in mutation.sql
    read, sent = ch.statements("memory_projection_failures")
    assert sent is mutation and read.kind == "query_all"
    assert _excludes_restricted(read.sql, read.params)
    assert "status = 'active'" in read.sql
    assert (read.params["orgs"], read.params["failure_ids"]) == (["dev"], [_READABLE, _HIDDEN])
    assert sequential == [("read", True), ("mutation", False)]
    assert out.resolved == 2  # the ids asked


@pytest.mark.asyncio
async def test_resolve_that_finds_nothing_sends_no_mutation(
    org_admin_with_hidden: RecordingCH,
) -> None:
    """The ids of failures outside the scope: the read answers none of them, so nothing is
    marked; the answer counts the ids asked."""
    from server.insights.api.models_ops import ProjectionFailureResolveInput
    from server.insights.app.ops import handle_projection_failures_resolve

    out = await handle_projection_failures_resolve(
        ProjectionFailureResolveInput(org="dev", failure_ids=[_HIDDEN])
    )
    (read,) = org_admin_with_hidden.statements("memory_projection_failures")
    assert read.kind == "query_all" and _excludes_restricted(read.sql, read.params)
    assert out.resolved == 1


@pytest.mark.asyncio
async def test_the_workers_mark_sends_the_mutation_alone() -> None:
    """A mark with no scope, as a worker's retry sends it, reads nothing first."""
    from server.memory.app.projection_failures import mark_resolved

    ch = RecordingCH()
    await mark_resolved(["dev", "acme"], [_READABLE, _HIDDEN], ch=ch)
    (mutation,) = ch.calls
    assert mutation.kind == "execute"
    assert mutation.sql.lstrip().startswith("ALTER TABLE loom.memory_projection_failures")
    assert set(mutation.params) == {"orgs", "failure_ids", "at"}
    assert mutation.params["orgs"] == ["acme", "dev"]
    assert mutation.params["failure_ids"] == [_READABLE, _HIDDEN]


@pytest.mark.asyncio
async def test_resolve_under_a_scope_of_two_parameters_changes_only_the_readable_rows(
    monkeypatch: pytest.MonkeyPatch, org_admin_with_hidden: RecordingCH, tmp_path: Path
) -> None:
    """Fails when the read holds a row against one parameter of the scope only: the
    failure of a namespace the first or the last parameter names would be resolved. Fails
    too when the read answers a failure the request did not name: one of a readable
    namespace would be resolved with the named ones. The mutation the table keeps names
    the ids, so it stays short under the long scope."""
    import server.auth.context as ctx
    from server.insights.api.models_ops import ProjectionFailureResolveInput
    from server.insights.app.ops import handle_projection_failures_resolve
    from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    # More names than one parameter carries: the scope binds them in two.
    names = [f"{i:04d}".ljust(64, "r") for i in range(1100)]

    async def hidden(org: str) -> list[str]:
        return names

    read: list[dict[str, Any]] = []
    marked: list[dict[str, Any]] = []

    class _WaitsCH(KeptCH):
        """KeptCH that waits for a mutation: its local process ends with the statement."""

        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None, **kw: Any
        ) -> list[Any]:
            read.append(dict(params or {}))
            return await super().query_all(sql, params, **kw)

        async def execute(
            self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
        ) -> None:
            marked.append(dict(params or {}))
            await super().execute(f"{sql} SETTINGS mutations_sync = 2", params)

    failures = {
        "team": "7d1b0c52-0000-4000-8000-000000000001",
        names[0]: "7d1b0c52-0000-4000-8000-000000000002",
        names[-1]: "7d1b0c52-0000-4000-8000-000000000003",
    }
    # A failure of a readable namespace that the request does not name.
    unnamed = {"notes": "7d1b0c52-0000-4000-8000-000000000004"}
    ch = _WaitsCH(
        tmp_path,
        ddl("memory_projection_failures"),
        "INSERT INTO loom.memory_projection_failures (failure_id, org, namespace, projection)"
        " VALUES "
        + ", ".join(
            f"('{fid}', 'dev', '{ns}', 'memory_chunks')"
            for ns, fid in {**failures, **unnamed}.items()
        ),
    )
    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", hidden)
    monkeypatch.setattr("server.memory.app.projection_failures.get_client", lambda: ch)

    out = await handle_projection_failures_resolve(
        ProjectionFailureResolveInput(org="dev", failure_ids=list(failures.values()))
    )
    assert out.resolved == len(failures)  # the ids sent
    (scoped,) = read
    assert scoped["ns_hidden"] + scoped["ns_hidden_1"] == names
    rows = await ch.query_all(
        "SELECT namespace, status, resolved_at FROM loom.memory_projection_failures"
    )
    assert {r["namespace"]: r["status"] for r in rows} == {
        "team": "resolved",
        "notes": "active",
        names[0]: "active",
        names[-1]: "active",
    }
    (params,) = marked
    assert set(params) == {"orgs", "failure_ids", "at"}
    assert params["failure_ids"] == [failures["team"]]
    resolved_at = {r["namespace"]: r["resolved_at"] for r in rows}
    assert resolved_at["team"] is not None, "the resolved row says when it was resolved"
    assert resolved_at["notes"] is None
    assert resolved_at[names[0]] is None and resolved_at[names[-1]] is None
    (kept,) = await ch.query_all(
        "SELECT length(command) AS bytes FROM system.mutations"
        " WHERE database = 'loom' AND table = 'memory_projection_failures'"
    )
    assert int(kept["bytes"]) < 2000


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["list", "retry", "resolve"])
async def test_an_unreadable_classification_reads_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, org_admin_with_hidden: RecordingCH, op: str
) -> None:
    import server.auth.context as ctx
    from server.insights.api import models_ops as m
    from server.insights.app import ops

    async def everything_hidden(org: str) -> list[str]:  # the classification read failed
        return ["*"]

    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", everything_hidden)
    if op == "list":
        out = await ops.handle_projection_failures_list(m.ProjectionFailureListInput(org="dev"))
        assert out.rows == []
    elif op == "retry":
        retried = await ops.handle_projection_failures_retry(
            m.ProjectionFailureRetryInput(org="dev")
        )
        assert retried.results == []
    else:
        resolved = await ops.handle_projection_failures_resolve(
            m.ProjectionFailureResolveInput(
                org="dev", failure_ids=["7d1b0c52-0000-4000-8000-000000000001"]
            )
        )
        assert resolved.resolved == 0
    assert org_admin_with_hidden.statements("memory_projection_failures") == []


@pytest.mark.asyncio
async def test_the_corpus_scope_is_the_one_the_builder_makes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The analyzer corpus EXPLAINs these statements with a copied admin scope; it must be
    the fragment `resolve_org_scope` builds."""
    import server.auth.context as ctx
    from server.auth import sharing
    from server.auth.context import resolve_org_scope
    from tests.analyzer.cases._common import NS, ORG
    from tests.analyzer.cases.planes import ADMIN_ORG_SCOPE

    admin = AuthInfo(
        subject="ops", org=ORG, namespaces=("*",), roles=(Role.ORG_ADMIN,), is_service_account=False
    )
    monkeypatch.setattr(ctx, "current_auth", lambda: admin)

    async def hidden(org: str) -> list[str]:
        return ["restricted"]

    async def readable(auth: AuthInfo, org: str) -> list[str]:
        return [NS]

    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", hidden)
    monkeypatch.setattr(sharing, "readable", readable)
    scope = await resolve_org_scope(ORG)
    assert scope == ADMIN_ORG_SCOPE


@pytest.mark.asyncio
async def test_a_platform_admin_is_held_to_the_restricted_rule_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform admin reads every collection but no restricted namespace it cannot read."""
    import server.auth.context as ctx
    from server.insights.api.models_ops import ProjectionFailureListInput
    from server.insights.app.ops import handle_projection_failures_list

    platform = AuthInfo(
        subject="root",
        org="*",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    monkeypatch.setattr(ctx, "current_auth", lambda: platform)

    async def hidden(org: str) -> list[str]:
        return ["restricted-ns"]

    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", hidden)
    ch = (
        RecordingCH()
        # the gate reads the admin's grants for the namespace its claim names
        .on("FROM loom.namespace_grants", [])
        .on("FROM loom.memory_projection_failures", [])
        .install(monkeypatch, "server.memory.app.projection_failures")
    )
    await handle_projection_failures_list(ProjectionFailureListInput(org="dev"))
    (call,) = ch.calls
    assert "namespace NOT IN {ns_hidden:Array(String)}" in call.sql
    assert call.params["ns_hidden"] == ["restricted-ns"]
    assert "col_prefix" not in call.params
