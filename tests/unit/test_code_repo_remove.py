"""A maintainer retires a repository index — registry and directory rows inactive,
every other code_* table keyed by the namespace purged (through a detached erasure
saga), the mirror removed when orphaned; the ingest worker skips deleted rows."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

import server.code.app.index.repo_registry as reg
import server.code.app.repo_admin as admin
import server.code.domain.index.repos as repos
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.api.models_repos import CodeRepoRemoveAllInput, CodeRepoRemoveInput
from server.code.app.index import retire
from server.core.errors import ValidationError
from server.operations.base import Role

# The scalar code repository these tests model (none is configured by default).
pytestmark = pytest.mark.usefixtures("scalar_code_repo")

ORG = "clickhouse"


class _CH:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.registry_active = True
        self.access: dict[str, Any] | None = None  # the namespace's registry row, every column
        self.columns = {
            "code_files": ["org", "namespace", "path"],
            "code_chunks": ["org", "namespace", "chunk_id"],
            "code_search_trace": ["org", "namespace", "query"],
            "code_repos": ["org", "namespace", "repo"],
            "code_scip_batches": ["batch_id"],  # no namespace axis → never purged
        }

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        if "system.columns" in sql:
            return [{"table": t, "cols": c} for t, c in self.columns.items()]
        return []

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        if sql.startswith("SELECT * FROM loom.code_repos"):
            return self.access
        if "loom.code_repos" in sql:
            return {"n": 1 if self.registry_active else 0}
        if "loom.namespaces" in sql:
            return {
                "org": ORG,
                "namespace": (params or {}).get("ns"),
                "active": True,
                "kind": "code",
                "updated_at": datetime(2026, 1, 1),
            }
        return None

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.executed.append(" ".join(sql.split()))
        if "INSERT INTO loom.code_repos" in sql:
            self.registry_active = False

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserted.append((table, rows))


@pytest.mark.asyncio
async def test_the_scan_names_every_code_table_with_a_namespace_axis_except_telemetry() -> None:
    ch = _CH()
    out = await retire.code_tables_keyed_by_namespace(ch)
    # telemetry, the registry row and a table without a namespace axis stay out
    assert sorted(out) == ["loom.code_chunks", "loom.code_files"]
    assert ch.executed == []  # the scan reads system.columns; the saga mutates


def test_mirror_is_kept_while_another_branch_uses_it() -> None:
    a = SimpleNamespace(org=ORG, namespace="code-w", git_dir="/x/w.git")
    b = SimpleNamespace(org=ORG, namespace="code-w-1-2", git_dir="/x/w.git")
    assert retire.mirror_still_used("/x/w.git", ORG, "code-w", [a, b]) is True
    assert retire.mirror_still_used("/x/w.git", ORG, "code-w", [a]) is False


@pytest.mark.asyncio
async def test_mirror_outside_the_self_service_root_is_never_deleted(tmp_path, monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path / "self"))
    operator = tmp_path / "operator.git"
    operator.mkdir()
    cfg = SimpleNamespace(org=ORG, namespace="code-op", git_dir=str(operator), label="op")
    assert await retire.remove_mirror_if_orphaned(cfg, [cfg]) is False and operator.exists()
    mine = tmp_path / "self" / "acme__w.git"
    mine.mkdir(parents=True)
    cfg2 = SimpleNamespace(org=ORG, namespace="code-w", git_dir=str(mine), label="w")
    assert await retire.remove_mirror_if_orphaned(cfg2, [cfg2]) is True and not mine.exists()


def test_a_removed_entry_s_mirror_goes_while_another_org_keeps_its_own(
    tmp_path, monkeypatch
) -> None:
    """A mirror is one org's: removing an entry removes its mirror when no other active
    entry of that org and repository names it, and another org's mirror of the same
    repository stays."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path))
    mine, theirs = (
        reg.row_to_config({"org": org, "namespace": "code-api", "repo": "acme/api"})
        for org in ("org-a", "org-b")
    )
    for cfg in (mine, theirs):
        os.makedirs(cfg.git_dir, exist_ok=True)
    assert asyncio.run(retire.remove_mirror_if_orphaned(mine, [mine, theirs])) is True
    assert not os.path.exists(mine.git_dir) and os.path.isdir(theirs.git_dir)


@pytest.fixture
def plane(monkeypatch):
    import server.core.ch as ch_mod
    import server.identity.app.namespace as ns_mod
    from server.settings import settings

    ch = _CH()
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(ns_mod, "get_client", lambda: ch)
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse", "repo": "ClickHouse/ClickHouse"}]',
    )
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "jwt_secret", "unit")
    reg.reset_for_tests()
    row = {
        "org": ORG,
        "namespace": "code-widgets",
        "repo": "acme/widgets",
        "git_remote": "",
        "git_branch": "main",
        "path_prefixes": [],
        "exclude": [],
        "classification": "standard",
        "join_policy": "open",
        "github_token_enc": "",
    }
    state = {"rows": [row]}

    async def _refresh(*, force: bool = False, ch: Any = None):
        repos.set_registry_repos(
            [reg.row_to_config(r) for r in state["rows"]]
            if ch_mod.get_client().registry_active
            else [],
            frozenset(),
        )
        return repos.registry_repos()

    monkeypatch.setattr(reg, "refresh_db_repos", _refresh)
    monkeypatch.setattr(repos, "_registry_namespaces", repos._registry_namespaces)
    monkeypatch.setattr(repos, "_registry_repos", repos._registry_repos)
    repos.set_registry_repos([reg.row_to_config(row)], frozenset())

    import server.code.store.index as code_repo_mod

    ch.states = []
    ch.stored = {}  # (org, namespace, key) -> value, what get_state_or_none answers

    class _CodeRepo(code_repo_mod.CodeRepo):
        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            ch.states.append((org, ns, key, value))
            ch.stored[(org, ns, key)] = value

        async def get_state_or_none(self, org: str, ns: str, key: str) -> str | None:
            return ch.stored.get((org, ns, key))

    monkeypatch.setattr(code_repo_mod, "CodeRepo", _CodeRepo)
    import server.erasure.app.saga as erasure_mod

    ch.sagas = []

    async def _detached(req):
        ch.sagas.append(req)
        return "era-1"

    monkeypatch.setattr(erasure_mod, "run_erasure_detached", _detached)
    import contextlib

    from server.core import leases

    ch.leases = []
    ch.registry_active_under_lease = []

    @contextlib.asynccontextmanager
    async def _holding(name: str, **kw: Any):  # the document-source lease
        ch.leases.append(name)
        yield True
        # Both retirements ran while it was held.
        ch.registry_active_under_lease.append(ch.registry_active)

    monkeypatch.setattr(leases, "holding", _holding)
    set_current_auth(
        AuthInfo(
            subject="alice@x",
            org=ORG,
            namespaces=("code-widgets",),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    yield ch
    set_current_auth(None)
    reg.reset_for_tests()


def _erasures(monkeypatch, rows: list[dict[str, Any]]) -> None:
    from server.erasure.app import ledger_reads

    async def _reaching(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return rows

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _reaching)


def _erasure(erasure_id: str, namespace: str = "code-gone") -> dict[str, Any]:
    scope = json.dumps({"namespaces": [namespace], "external": False})
    return {"erasure_id": erasure_id, "scope_type": "namespace_list", "scope_value": scope}


@pytest.mark.asyncio
async def test_a_repeated_remove_names_the_unfinished_erasure_of_a_retired_entry(
    plane, monkeypatch
) -> None:
    user = {"erasure_id": "era-6", "scope_type": "user_id", "scope_value": "bob"}
    _erasures(monkeypatch, [user, _erasure("era-8", "code-x"), _erasure("era-7")])
    out = await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-gone", confirm="code-gone")
    )
    assert out.erasure_id == "era-7" and not out.registry_deactivated
    assert plane.sagas == [] and plane.inserted == []  # nothing started, nothing recorded


@pytest.mark.asyncio
async def test_a_remove_of_a_name_no_unfinished_erasure_names_is_not_a_repo(
    plane, monkeypatch
) -> None:
    user = {"erasure_id": "era-6", "scope_type": "user_id", "scope_value": "bob"}
    _erasures(monkeypatch, [user, _erasure("era-8", "code-x")])
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-gone", confirm="code-gone")
        )
    assert ei.value.to_detail()["code"] == "NOT_A_REPO"
    assert plane.sagas == []


@pytest.mark.asyncio
async def test_remove_retires_registry_directory_and_rows(plane) -> None:
    out = await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    )
    assert out.registry_deactivated and out.directory_deactivated
    # The rows leave through a detached, loom-only saga
    assert out.purged_tables == 2 and out.erasure_id == "era-1"
    (req,) = plane.sagas
    assert req.scope_type == "namespace_list" and not req.external
    assert json.loads(req.scope_value) == {"namespaces": ["code-widgets"], "external": False}
    assert req.requester == "alice@x"
    assert (
        plane.inserted
        and plane.inserted[0][0] == "loom.namespaces"
        and plane.inserted[0][1][0]["active"] is False
    )
    assert any(
        "INSERT INTO loom.code_repos SELECT * REPLACE (false AS active" in s for s in plane.executed
    )


@pytest.mark.asyncio
async def test_a_removal_near_its_write_deadline_answers_504_before_the_registry_row(
    plane, monkeypatch
) -> None:
    """Past the registry row a retry finds no repository to purge, so a call with a minute
    or less left before its write deadline is refused while the repository is still there,
    with its tracker links and sources, and its retry removes it."""
    from server.core import write_deadline
    from server.core.errors import RequestDeadlineError
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(write_deadline, "time", SimpleNamespace(monotonic=clock.monotonic))
    sources_off = _spy_sources(monkeypatch)
    from server.tracker.app import binding

    plane.stored[(ORG, "code-widgets", binding.OVERRIDE_KEY)] = "tracker-widgets"
    remove = CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    write_deadline.start()
    clock.advance(write_deadline.DEADLINE_S - write_deadline.HANDOFF_BEFORE_DEADLINE_S)
    with pytest.raises(RequestDeadlineError, match="too close to the request's write deadline"):
        await admin.handle_code_repo_remove(remove)
    assert plane.registry_active and plane.sagas == [] and plane.inserted == []
    assert sources_off == [] and _links_emptied(plane) == []
    write_deadline.clear()
    write_deadline.start()  # the retry's own
    out = await admin.handle_code_repo_remove(remove)
    assert out.registry_deactivated and out.erasure_id == "era-1"


@pytest.mark.asyncio
async def test_remove_refusals(plane) -> None:
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="nope")
        )
    assert ei.value.to_detail()["code"] == "CONFIRM_REQUIRED"
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="nothing", confirm="nothing")
        )
    assert ei.value.to_detail()["code"] == "NOT_A_REPO"


def _holds(monkeypatch, *answers: Any) -> list[int]:
    """The namespace's active holds answer each of `answers` in turn (a list of holds, or
    an exception raised), the last one for every later read; the reads' count."""
    from server.knowledge.app import legal_holds

    reads: list[int] = []

    async def active(_org: str, _ns: str) -> list[Any]:
        reads.append(1)
        answer = answers[min(len(reads), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(legal_holds, "_active_holds", active)
    return reads


_HOLD = SimpleNamespace(hold_no=1, label="H-1")


@pytest.mark.asyncio
async def test_a_held_namespace_refuses_the_removal_before_any_write(plane, monkeypatch) -> None:
    """423 under the lock a placement writes under, before the tracker links, the sources
    and the registry row: a retry after the release still finds the repository."""
    from server.core.errors import LegalHoldError
    from server.tracker.app import binding

    held = [_HOLD]
    _holds(monkeypatch, held)
    sources_off = _spy_sources(monkeypatch)
    plane.stored[(ORG, "code-widgets", binding.OVERRIDE_KEY)] = "tracker-widgets"
    remove = CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    with pytest.raises(LegalHoldError) as ei:
        await admin.handle_code_repo_remove(remove)
    assert ei.value.status_code == 423 and ei.value.extra["hold_ids"] == ["H-1"]
    assert plane.registry_active and plane.sagas == [] and plane.inserted == []
    assert sources_off == [] and _links_emptied(plane) == []
    held.clear()  # released
    out = await admin.handle_code_repo_remove(remove)
    assert out.registry_deactivated and out.erasure_id == "era-1"
    assert out.namespace_under_legal_hold is False


@pytest.mark.asyncio
async def test_a_hold_landing_during_the_removal_keeps_the_namespace_and_erases_the_rest(
    plane, monkeypatch
) -> None:
    """The removal's own check passed; a hold placed before its namespace delete refuses
    that delete. The repository is retired, the namespace stays with its directory row,
    and the erasure still starts over it, skipping the held documents."""
    _holds(monkeypatch, [], [_HOLD])
    out = await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    )
    assert out.namespace_under_legal_hold is True
    assert (out.registry_deactivated, out.directory_deactivated) == (True, False)
    (req,) = plane.sagas
    assert json.loads(req.scope_value)["namespaces"] == ["code-widgets"]
    assert out.erasure_id == "era-1"
    assert not any(table == "loom.namespaces" for table, _ in plane.inserted)


@pytest.mark.asyncio
async def test_holds_unread_at_the_namespace_delete_refuse_with_503(plane, monkeypatch) -> None:
    from server.core.errors import HoldsUnreadableError
    from server.knowledge.domain.legal_holds import HoldsUnreadable

    _holds(monkeypatch, [], HoldsUnreadable("ValueError"))
    with pytest.raises(HoldsUnreadableError) as ei:
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
        )
    assert ei.value.status_code == 503
    assert plane.sagas == [] and not any(t == "loom.namespaces" for t, _ in plane.inserted)


def _journal(monkeypatch, *held: str) -> list[tuple[str, str]]:
    """A journal store, and holds on the `held` namespaces. Answers the governance records
    written, as (kind, namespace), and each branch's source retirement, as ("sources",
    namespace), in the order they ran."""
    from server.core import governance_journal
    from server.core.store import governance_outbox
    from server.knowledge.app import legal_holds, sources

    events: list[tuple[str, str]] = []
    real = sources.deactivate_namespace_sources

    async def insert_ch(rows: list[dict[str, Any]], **_: Any) -> None:
        events.extend((r["kind"], r["namespace"]) for r in rows)

    async def retire_sources(org: str, namespace: str, *a: Any, **k: Any) -> Any:
        events.append(("sources", namespace))
        return await real(org, namespace, *a, **k)

    async def active(_org: str, namespace: str) -> list[Any]:
        return [_HOLD] if namespace in held else []

    monkeypatch.setattr(governance_journal, "store", lambda: "bucket")
    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    monkeypatch.setattr(sources, "deactivate_namespace_sources", retire_sources)
    monkeypatch.setattr(legal_holds, "_active_holds", active)
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [True, False])
async def test_remove_records_its_removal_once_no_hold_refuses_it(plane, monkeypatch, held) -> None:
    """Fails when `code.repo.remove` writes its governance record before the hold check
    under its locks, or after its first write: replaying a refused removal's record would
    erase a namespace the hold protects."""
    from server.core.errors import LegalHoldError

    events = _journal(monkeypatch, *(["code-widgets"] if held else []))
    remove = admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    )
    if held:
        with pytest.raises(LegalHoldError):
            await remove
        assert events == [] and plane.registry_active
    else:
        await remove
        assert events == [
            ("code.repo.remove", "code-widgets"),
            ("sources", "code-widgets"),
            ("namespace.delete", "code-widgets"),
        ]


@pytest.mark.asyncio
async def test_an_erasure_whose_record_is_refused_answers_the_repository_retired(
    plane, monkeypatch
) -> None:
    """Fails when `code.repo.remove` answers the erasure's refused governance record with
    its "nothing changed": the repository is retired by then and a retry finds none, so
    the answer names it retired and not erased, for `erasure.request`."""
    import server.erasure.app.saga as erasure_mod
    from server.core.errors import BackendUnavailableError, GovernanceOutboxUnavailable

    async def refused(_req: Any) -> str:
        raise GovernanceOutboxUnavailable()

    monkeypatch.setattr(erasure_mod, "run_erasure_detached", refused)
    with pytest.raises(BackendUnavailableError) as ei:
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
        )
    assert not isinstance(ei.value, GovernanceOutboxUnavailable)
    assert ei.value.to_detail()["message"].startswith("'code-widgets' was retired, and not erased")
    assert "erasure.request" in ei.value.to_detail()["message"]
    assert not plane.registry_active


@pytest.mark.asyncio
async def test_ingest_skips_a_namespace_whose_directory_row_is_inactive(monkeypatch) -> None:
    import server.code.app.index.ingest_pass as ci
    import server.core.ch as ch_mod

    class _Dir:
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            return [{"org": ORG, "namespace": "code-gone"}]

    monkeypatch.setattr(ch_mod, "get_client", lambda: _Dir())
    monkeypatch.setattr(
        repos,
        "configured_repos",
        lambda: [
            SimpleNamespace(org=ORG, namespace="code-gone", label="g"),
            SimpleNamespace(org=ORG, namespace="code-live", label="l"),
        ],
    )
    assert await ci._inactive_namespaces() == {(ORG, "code-gone")}


@pytest.mark.asyncio
async def test_registry_deactivation_filters_the_live_row_before_replacing_active() -> None:
    """ClickHouse resolves a SELECT's REPLACE alias inside that SELECT's WHERE, so the
    `active` filter must sit in a subquery or it reads `false` and the INSERT writes no
    row while the retire reports the registry row deactivated."""
    import re

    ch = _CH()
    assert await retire.deactivate_registry_row(ch, ORG, "code-widgets") is True
    (stmt,) = [s for s in ch.executed if s.startswith("INSERT INTO loom.code_repos")]
    outer, _, inner = stmt.partition("FROM (")
    assert "REPLACE (false AS active" in outer and "WHERE" not in outer
    assert re.search(r"FROM loom\.code_repos FINAL WHERE .*\bAND active\s*\)$", inner)


@pytest.mark.asyncio
async def test_the_retired_registry_version_holds_no_fetch_token() -> None:
    """No build reads a removed repository's token back, so its retired version keeps
    none: a copy would outlive the namespace and be sealed again at every rotation."""
    ch = _CH()
    assert await retire.deactivate_registry_row(ch, ORG, "code-widgets") is True
    (stmt,) = [s for s in ch.executed if s.startswith("INSERT INTO loom.code_repos")]
    outer = stmt.partition("FROM (")[0]
    assert "'' AS github_token_enc" in outer


@pytest.mark.asyncio
async def test_the_scan_leaves_out_views_and_tables_a_refresh_replaces() -> None:
    """A mutation on a `TO` view is forwarded to its target, and one on a table a
    refreshable view replaces whole never finishes: both are left to the statement."""
    ch = _CH()
    seen: list[str] = []
    orig = ch.query_all

    async def spy(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        seen.append(sql)
        return await orig(sql, params)

    ch.query_all = spy  # type: ignore[method-assign]
    await retire.code_tables_keyed_by_namespace(ch)
    sql = seen[0]
    assert "engine NOT LIKE '%View%'" in sql
    assert "engine = 'MaterializedView'" in sql and "NOT match(create_table_query" in sql
    assert r"\\bAPPEND\\b" in sql  # an APPEND refresh target takes mutations like any table


class _RefreshCH:
    def __init__(self, views: list[str], refuse: bool = False) -> None:
        self.views = views
        self.refuse = refuse
        self.executed: list[str] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return [{"view": v} for v in self.views] if "SELECT name AS view" in sql else []

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        if self.refuse:
            raise RuntimeError("ACCESS_DENIED")
        self.executed.append(sql)


@pytest.mark.asyncio
async def test_refresh_code_views_starts_each_refresh_and_tolerates_a_refusal() -> None:
    ch = _RefreshCH(["code_term_df_refresh"])
    assert await retire.refresh_code_views(ch) == ["code_term_df_refresh"]
    assert ch.executed == ["SYSTEM REFRESH VIEW loom.`code_term_df_refresh`"]
    refused = _RefreshCH(["code_term_df_refresh"], refuse=True)
    assert await retire.refresh_code_views(refused) == []


@pytest.mark.asyncio
async def test_remove_retires_the_namespaces_document_sources(plane, monkeypatch) -> None:
    source = {
        "org": ORG,
        "namespace": "code-widgets",
        "name": "design-decks",
        "kind": "gdrive",
        "config_json": '{"folder_ids": ["1AbCdEfGhIjKlMnOp"]}',
        "credential_enc": "sealed",
        "created_by": "alice@x",
        "active": True,
    }
    plain = plane.query_all

    async def _query_all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "FROM loom.knowledge_sources" in sql:
            assert params == {"org": ORG, "ns": "code-widgets"}
            retired = any(t == "loom.knowledge_sources" for t, _ in plane.inserted)
            return [] if retired else [source]
        return await plain(sql, params)

    monkeypatch.setattr(plane, "query_all", _query_all)
    out = await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    )
    assert out.sources_deactivated == ["design-decks"]
    [row] = [r for table, rows in plane.inserted if table == "loom.knowledge_sources" for r in rows]
    assert (row["name"], row["active"], row["credential_enc"]) == ("design-decks", False, "")
    assert row["kind"] == "gdrive" and row["created_by"] == "alice@x"


@pytest.mark.asyncio
async def test_remove_names_a_source_added_between_its_two_retirements(plane, monkeypatch) -> None:
    """An add that lands after the repository's retirement and before its namespace's
    delete is retired by the delete, and named too."""

    def _row(name: str) -> dict[str, Any]:
        return {
            "org": ORG,
            "namespace": "code-widgets",
            "name": name,
            "kind": "gdrive",
            "config_json": '{"folder_ids": ["1AbCdEfGhIjKlMnOp"]}',
            "credential_enc": "sealed",
            "created_by": "alice@x",
            "active": True,
        }

    plain = plane.query_all
    reads = 0

    async def _query_all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        nonlocal reads
        if "FROM loom.knowledge_sources" in sql:
            reads += 1
            return [_row("design-decks")] if reads == 1 else [_row("late-add")]
        return await plain(sql, params)

    monkeypatch.setattr(plane, "query_all", _query_all)
    out = await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    )
    assert out.sources_deactivated == ["design-decks", "late-add"]


@pytest.mark.asyncio
async def test_a_failed_source_retirement_leaves_the_repository_to_retry(
    plane, monkeypatch
) -> None:
    import server.knowledge.app.sources as knowledge_sources

    async def _fail(org: str, namespace: str) -> list[str]:
        raise RuntimeError("clickhouse went away")

    monkeypatch.setattr(knowledge_sources, "deactivate_namespace_sources", _fail)
    with pytest.raises(RuntimeError):
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
        )
    # Nothing of the repository was retired, so the same call can run again.
    assert plane.registry_active and plane.executed == [] and plane.inserted == []
    assert plane.sagas == []


@pytest.mark.asyncio
async def test_remove_retires_sources_and_registry_row_under_one_lease(plane) -> None:
    await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    )
    # The lease every source write of the namespace takes, held across both
    # retirements, then again by the namespace delete, which retires any source an
    # add landed in between.
    assert plane.leases == [f"knowledge-source:{ORG}:code-widgets"] * 2
    assert plane.registry_active_under_lease == [False, False]


@pytest.mark.asyncio
async def test_remove_deactivates_the_registry_row_under_the_account_claim(
    plane, monkeypatch
) -> None:
    # code.repo.set_access holds it from its read of the row to its write.
    from contextlib import asynccontextmanager

    from server.code.app.index import retire

    held: list[str] = []
    real, deactivate = admin.account_change, retire.deactivate_registry_row

    @asynccontextmanager
    async def account(org: str, ns: str, **k: Any) -> Any:
        async with real(org, ns, **k):
            held.append(ns)
            yield
            held.remove(ns)

    async def _deactivate(ch: Any, org: str, ns: str) -> bool:
        assert held == [ns]
        return await deactivate(ch, org, ns)

    monkeypatch.setattr(admin, "account_change", account)
    monkeypatch.setattr(retire, "deactivate_registry_row", _deactivate)
    await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    )
    assert plane.registry_active_under_lease == [False, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("lease", ["busy", "down"])
async def test_remove_refuses_without_the_lease_and_writes_nothing(
    plane, monkeypatch, lease: str
) -> None:
    import contextlib

    from server.core import leases
    from server.core.errors import OverloadedError

    @contextlib.asynccontextmanager
    async def _holding(name: str, **kw: Any):
        if lease == "down":
            raise leases.LeaseUnavailable("the lease store did not answer")
        yield False

    monkeypatch.setattr(leases, "holding", _holding)
    expected = OverloadedError if lease == "busy" else leases.LeaseUnavailable
    with pytest.raises(expected):
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
        )
    assert plane.registry_active and plane.inserted == [] and plane.sagas == []
    assert plane.states == []  # a refused removal leaves the live repository's links


@pytest.mark.asyncio
async def test_remove_refuses_on_a_busy_account_claim_and_writes_nothing(
    plane, monkeypatch
) -> None:
    # A code.repo.set_access holding it: the removal refuses before any write.
    from contextlib import asynccontextmanager

    from server.core.errors import GrantBusyError

    @asynccontextmanager
    async def busy(org: str, ns: str, **k: Any) -> Any:
        raise GrantBusyError("busy")
        yield

    monkeypatch.setattr(admin, "account_change", busy)
    with pytest.raises(GrantBusyError):
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
        )
    assert plane.registry_active and plane.inserted == [] and plane.sagas == []
    assert plane.states == []


@pytest.mark.asyncio
async def test_remove_empties_the_tracker_links_before_it_deactivates_or_purges(
    plane, monkeypatch
) -> None:
    """The purge is detached: a namespace of the same name registered again before it
    runs must not follow the removed branch's source or links."""
    import server.erasure.app.saga as erasure_mod
    from server.knowledge.app import sources
    from server.tracker.app import binding

    def _links() -> list[tuple[str, str, str, str]]:
        keys = (binding.OVERRIDE_KEY, binding.BRANCH_OF_KEY)
        return sorted(r for r in plane.states if r[2] in keys)

    seen: dict[str, list[Any]] = {}
    real_sources, real_registry = (
        sources.deactivate_namespace_sources,
        retire.deactivate_registry_row,
    )
    real_saga = erasure_mod.run_erasure_detached

    async def _sources(*a: Any, **k: Any) -> Any:
        seen["sources"] = _links()
        return await real_sources(*a, **k)

    async def _registry(*a: Any, **k: Any) -> Any:
        seen["registry"] = _links()
        return await real_registry(*a, **k)

    async def _saga(req: Any) -> Any:
        seen["saga"] = _links()
        return await real_saga(req)

    monkeypatch.setattr(sources, "deactivate_namespace_sources", _sources)
    monkeypatch.setattr(retire, "deactivate_registry_row", _registry)
    monkeypatch.setattr(erasure_mod, "run_erasure_detached", _saga)
    plane.stored[(ORG, "code-widgets", binding.OVERRIDE_KEY)] = "tracker-widgets"
    plane.stored[(ORG, "code-widgets", binding.BRANCH_OF_KEY)] = "code-root"
    binding.reset_overrides_for_tests(
        {(ORG, "code-widgets"): "tracker-widgets"},
        branches={(ORG, "code-widgets"): "code-root"},
    )
    try:
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
        )
        # this replica's snapshot drops the name at once
        assert binding.override_for(ORG, "code-widgets") is None
        assert (ORG, "code-widgets") not in binding._BRANCH_OF
    finally:
        binding.reset_overrides_for_tests()
    emptied = [
        (ORG, "code-widgets", binding.OVERRIDE_KEY, ""),
        (ORG, "code-widgets", binding.BRANCH_OF_KEY, ""),
    ]
    assert seen == {"sources": emptied, "registry": emptied, "saga": emptied}


@pytest.mark.asyncio
async def test_remove_writes_no_qa_binding_row_for_a_namespace_that_had_none(
    plane, monkeypatch
) -> None:
    """An empty `qa_binding` reads as cleared: one written for a namespace that never had
    links would hide the operator's map from a namespace of the same name until the purge."""
    from server.tracker.app import binding

    plane.stored[(ORG, "code-widgets", binding.BRANCH_OF_KEY)] = "code-root"
    await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
    )
    keys = (binding.OVERRIDE_KEY, binding.BRANCH_OF_KEY)
    assert [r for r in plane.states if r[2] in keys] == [
        (ORG, "code-widgets", binding.BRANCH_OF_KEY, "")
    ]


@pytest.mark.asyncio
async def test_a_failed_link_clear_stops_the_removal_before_it_deactivates_anything(
    plane, monkeypatch
) -> None:
    """The clear runs first so a failure leaves the repository registered to retry: no
    source, registry row or purge is touched."""
    import server.code.store.index as code_repo_mod
    from server.knowledge.app import sources
    from server.tracker.app import binding

    touched: list[str] = []

    async def _boom(self: Any, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        raise RuntimeError("store write failed")

    async def _sources(*a: Any, **k: Any) -> Any:
        touched.append("sources")

    monkeypatch.setattr(code_repo_mod.CodeRepo, "set_state", _boom)
    monkeypatch.setattr(sources, "deactivate_namespace_sources", _sources)
    plane.stored[(ORG, "code-widgets", binding.OVERRIDE_KEY)] = "tracker-widgets"
    with pytest.raises(RuntimeError, match="store write failed"):
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-widgets", confirm="code-widgets")
        )
    assert touched == []
    assert plane.registry_active and plane.inserted == [] and plane.sagas == []


# A maintainer's access row for the operator entry's namespace.
_ACCESS = {
    "org": ORG,
    "namespace": "code-clickhouse",
    "classification": "standard",
    "join_policy": "closed",
    "row_kind": "access",
    "active": True,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("access", [None, _ACCESS])
async def test_remove_retires_an_operator_entry_with_a_removed_page_row(
    plane, access: dict[str, Any] | None
) -> None:
    """The entry LOOM_CODE_REPOS_JSON lists is retired like a page entry, and the
    retirement is a removed page row for its namespace: the row every build reads as a
    namespace no operator entry is listed for. Over an access row it keeps that row's join
    policy, so the journal records the entry going inactive and no widened policy."""
    from datetime import datetime

    from server.code.app.index.repo_registry import remote_for
    from server.core.governance_fields import classify

    plane.access = access
    cfg = repos.repo_for_namespace(ORG, "code-clickhouse")
    assert cfg is not None and cfg.source != "registry"
    out = await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-clickhouse", confirm="code-clickhouse")
    )
    assert out.registry_deactivated and out.directory_deactivated
    assert out.repo == "ClickHouse/ClickHouse" and out.erasure_id == "era-1"
    (req,) = plane.sagas
    assert json.loads(req.scope_value)["namespaces"] == ["code-clickhouse"]
    [row] = [r for table, rows in plane.inserted if table == "loom.code_repos" for r in rows]
    stamped = {k: row.pop(k) for k in ("created_at", "updated_at", "version")}
    assert row == {
        "org": ORG,
        "namespace": "code-clickhouse",
        "repo": "ClickHouse/ClickHouse",
        "git_remote": cfg.git_remote or remote_for("ClickHouse/ClickHouse"),
        "git_branch": cfg.git_branch,
        "classification": cfg.classification,
        **({"join_policy": "closed"} if access else {}),
        "row_kind": "page",
        "created_by": "alice@x",
        "active": False,
    }
    if access:
        found = classify("loom.code_repos", access, row)
        assert set(found.restrictive) == {"active"} and not found.widening
    assert isinstance(stamped["created_at"], datetime)
    assert stamped["updated_at"] == stamped["created_at"]
    assert isinstance(stamped["version"], int) and stamped["version"] > 0
    # The page entry's registry row is left as it was.
    assert not any("REPLACE (false AS active" in sql for sql in plane.executed)


@pytest.mark.asyncio
async def test_an_operator_entry_with_self_service_off_is_refused(plane, monkeypatch) -> None:
    """No registry is read with self-service off, so no retirement would hold."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-clickhouse", confirm="code-clickhouse")
        )
    assert ei.value.to_detail()["code"] == "REPO_FROM_CONFIG"
    assert plane.inserted == [] and plane.sagas == []


@pytest.mark.asyncio
async def test_a_retired_operator_entry_is_not_listed_while_the_config_lists_it(
    monkeypatch, caplog
) -> None:
    """A registry read that holds the retirement row drops the entry from the configured
    repositories: no worker indexes it and no op serves it."""
    from server.settings import settings

    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-go", "repo": "acme/go"},'
        ' {"namespace": "code-py", "repo": "acme/py"}]',
    )
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    reg.reset_for_tests()
    retired = {
        "org": ORG,
        "namespace": "code-go",
        "repo": "",
        "row_kind": "page",
        "active": False,
    }

    class _Rows:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "row_kind = 'page'" in sql
            return [retired]

    assert await reg.read_registry(_Rows()) is True
    try:
        with caplog.at_level("WARNING", logger="loom.code_index.repos"):
            assert [c.namespace for c in repos.configured_repos()] == ["code-py"]
        assert "remove the entry from the deployment configuration" in caplog.text
        assert repos.repo_for_namespace(ORG, "code-go") is None
    finally:
        reg.reset_for_tests()


@pytest.mark.asyncio
async def test_an_add_under_the_retired_namespace_lists_the_page_entry(monkeypatch) -> None:
    """The page's add writes the retired namespace's row active again: the registry
    entry is listed there, and the configured entry stays skipped."""
    from server.settings import settings

    monkeypatch.setattr(
        settings, "code_repos_json", '[{"namespace": "code-go", "repo": "acme/go"}]'
    )
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "jwt_secret", "unit")
    reg.reset_for_tests()
    added = {
        "org": ORG,
        "namespace": reg.namespace_for("acme/go", "main"),
        "repo": "acme/go",
        "git_branch": "main",
        "row_kind": "page",
        "active": True,
        "github_token_enc": "",
    }
    assert added["namespace"] == "code-go"

    class _Rows:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [added]

    assert await reg.read_registry(_Rows()) is True
    try:
        [entry] = repos.configured_repos()
        assert (entry.namespace, entry.source) == ("code-go", "registry")
    finally:
        reg.reset_for_tests()


def test_with_self_service_off_a_retired_entry_is_listed_again(monkeypatch) -> None:
    """No registry is read with self-service off, so the retirement row is not either:
    the docs tell the operator to remove a retired entry before switching it off."""
    from server.settings import settings

    monkeypatch.setattr(
        settings, "code_repos_json", '[{"namespace": "code-go", "repo": "acme/go"}]'
    )
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    reg.reset_for_tests()
    try:
        repos.set_registry_repos([], frozenset({(ORG, "code-go")}))
        assert repos.configured_repos() == []
        monkeypatch.setattr(settings, "code_self_service_enabled", False)
        assert [c.namespace for c in repos.configured_repos()] == ["code-go"]
    finally:
        reg.reset_for_tests()


def _widgets(namespace: str, branch: str) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "repo": "acme/widgets",
        "git_remote": "",
        "git_branch": branch,
        "path_prefixes": [],
        "exclude": [],
        "classification": "standard",
        "join_policy": "open",
        "github_token_enc": "",
        "row_kind": "page",
    }


@pytest.fixture
def widgets(plane, monkeypatch):
    """acme/widgets with three branches: two added from the page and one the
    configuration lists. `allowed` is where the caller holds ADMIN."""
    from server.auth import authz
    from server.settings import settings

    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse", "repo": "ClickHouse/ClickHouse"},'
        ' {"namespace": "code-widgets-26-1", "repo": "acme/widgets", "git_branch": "26.1"}]',
    )
    rows = [_widgets("code-widgets", "main"), _widgets("code-widgets-1-2", "1.2")]

    async def _refresh(*, force: bool = False, ch: Any = None):
        repos.set_registry_repos([reg.row_to_config(r) for r in rows], frozenset())
        return repos.registry_repos()

    monkeypatch.setattr(reg, "refresh_db_repos", _refresh)
    plane.allowed = {"code-widgets", "code-widgets-1-2", "code-widgets-26-1"}

    async def _reach(org: str, ns: str, role: Any = None) -> bool | None:
        assert org == ORG and role == Role.ADMIN
        return None if "?" in plane.allowed else ns in plane.allowed

    monkeypatch.setattr(authz, "row_reach", _reach)
    return plane


WIDGETS = ["code-widgets", "code-widgets-1-2", "code-widgets-26-1"]


def _remove_all(namespaces: list[str] = WIDGETS, **kw: str) -> CodeRepoRemoveAllInput:
    args = {"org": ORG, "namespace": "code-widgets", "confirm": "acme/widgets", **kw}
    return CodeRepoRemoveAllInput(**args, namespaces=namespaces)


def _erased(plane) -> list[str]:
    """The namespaces of the one erasure saga a bulk retirement starts, if any."""
    assert len(plane.sagas) <= 1
    return [ns for req in plane.sagas for ns in json.loads(req.scope_value)["namespaces"]]


@pytest.mark.asyncio
async def test_remove_all_retires_every_branch_however_it_was_added(widgets) -> None:
    out = await admin.handle_code_repo_remove_all(_remove_all())
    assert out.repo == "acme/widgets" and out.refused == []
    # The page's branch order (release branches newest first), the named branch last,
    # so a retry still finds the repository by it.
    assert [r.namespace for r in out.removed] == [
        "code-widgets-26-1",
        "code-widgets-1-2",
        "code-widgets",
    ]
    # One saga over every branch: one mutation per table, not one per branch.
    assert _erased(widgets) == [r.namespace for r in out.removed]
    assert {r.erasure_id for r in out.removed} == {"era-1"}
    [retired] = [r for t, rows in widgets.inserted if t == "loom.code_repos" for r in rows]
    assert (retired["namespace"], retired["row_kind"], retired["active"]) == (
        "code-widgets-26-1",
        "page",
        False,
    )


@pytest.mark.asyncio
async def test_remove_all_near_its_write_deadline_retires_no_branch(widgets, monkeypatch) -> None:
    """Each branch is checked before its first write, as `code.repo.remove` is: with a
    minute or less to the write deadline every branch stays listed with its tracker links
    and sources, to retry, and nothing is erased."""
    from server.core import write_deadline
    from server.tracker.app import binding
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(write_deadline, "time", SimpleNamespace(monotonic=clock.monotonic))
    sources_off = _spy_sources(monkeypatch)
    for ns in WIDGETS:
        widgets.stored[(ORG, ns, binding.OVERRIDE_KEY)] = "tracker-widgets"
    write_deadline.start()
    clock.advance(write_deadline.DEADLINE_S - write_deadline.HANDOFF_BEFORE_DEADLINE_S)
    try:
        out = await admin.handle_code_repo_remove_all(_remove_all())
    finally:
        write_deadline.clear()
    assert out.removed == [] and widgets.sagas == []
    assert {(r.code, r.retired) for r in out.refused} == {("REQUEST_DEADLINE", False)}
    assert sorted(r.namespace for r in out.refused) == sorted(WIDGETS)
    assert sources_off == [] and _links_emptied(widgets) == []


@pytest.mark.asyncio
async def test_remove_all_records_only_the_branches_no_hold_refuses(widgets, monkeypatch) -> None:
    """Fails when `code.repo.remove_all` records its branches before each one's hold check
    under its locks: replaying the record would erase the held branch, which stays listed.
    Each other branch is recorded before its first write."""
    events = _journal(monkeypatch, "code-widgets-1-2")
    out = await admin.handle_code_repo_remove_all(_remove_all())
    assert [(r.namespace, r.code, r.retired) for r in out.refused] == [
        ("code-widgets-1-2", "LEGAL_HOLD", False)
    ]
    assert [r.namespace for r in out.removed] == ["code-widgets-26-1", "code-widgets"]
    assert events == [
        ("code.repo.remove_all", "code-widgets-26-1"),
        ("sources", "code-widgets-26-1"),
        ("namespace.delete", "code-widgets-26-1"),
        ("code.repo.remove_all", "code-widgets"),
        ("sources", "code-widgets"),
        ("namespace.delete", "code-widgets"),
    ]


def _spy_sources(monkeypatch) -> list[str]:
    """The namespaces whose sources a removal retired."""
    from server.knowledge.app import sources

    seen: list[str] = []
    real = sources.deactivate_namespace_sources

    async def _sources(org: str, namespace: str, *a: Any, **k: Any) -> Any:
        seen.append(namespace)
        return await real(org, namespace, *a, **k)

    monkeypatch.setattr(sources, "deactivate_namespace_sources", _sources)
    return seen


def _links_emptied(plane) -> list[tuple[str, ...]]:
    """The tracker link rows a removal emptied."""
    from server.tracker.app import binding

    keys = (binding.OVERRIDE_KEY, binding.BRANCH_OF_KEY)
    return [r for r in plane.states if r[2] in keys and r[3] == ""]


@pytest.mark.asyncio
async def test_the_mirror_goes_only_after_the_erasure_is_registered(widgets, monkeypatch) -> None:
    """A process that dies between the directory delete and the saga's ledger row leaves a
    retired namespace that nothing erases, so no slower step sits in between: each op
    removes the mirror after the saga is registered."""
    sagas_at_mirror: list[int] = []

    async def _mirror(cfg: Any, repos: Any) -> bool:
        sagas_at_mirror.append(len(widgets.sagas))
        return True

    monkeypatch.setattr(retire, "remove_mirror_if_orphaned", _mirror)
    one = await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-widgets-1-2", confirm="code-widgets-1-2")
    )
    assert one.mirror_removed and sagas_at_mirror == [1]
    out = await admin.handle_code_repo_remove_all(
        _remove_all(["code-widgets", "code-widgets-26-1"])
    )
    assert [r.mirror_removed for r in out.removed] == [True, True]
    assert sagas_at_mirror == [1, 2, 2]


# A page entry's registry write, and an operator entry's: (namespace, repository, entry).
_ENTRIES = [
    ("code-widgets", "acme/widgets", "page"),
    ("code-clickhouse", "ClickHouse/ClickHouse", "operator"),
]
_WRITERS = {"page": (retire, "deactivate_registry_row"), "operator": (reg, "retire_operator_entry")}


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["remove", "remove_all"])
@pytest.mark.parametrize(("ns", "repo", "entry"), _ENTRIES)
async def test_a_registry_write_the_change_bound_cuts_still_retires(
    plane, monkeypatch, caplog, op: str, ns: str, repo: str, entry: str
) -> None:
    """The write runs to its end past the account claim's change bound; once it landed the
    retirement goes on to the namespace delete and the erasure, as a retry would find no
    entry to retire. A page entry's write deactivates its registry row, an operator
    entry's writes a removed page row."""
    from server.auth import authz, grant_claims

    async def _reach(org: str, ns: str, role: Any = None) -> bool:
        return True

    module, name = _WRITERS[entry]
    real = getattr(module, name)
    change_s = 7.25  # the bound's own delay, to tell it apart; ample for the steps before
    real_timeout, bounds = asyncio.timeout, []

    def _timeout(delay: float | None) -> Any:
        timeout = real_timeout(delay)
        if delay == change_s:
            bounds.append(timeout)
        return timeout

    async def _cut(*a: Any, **k: Any) -> Any:
        (bound,) = bounds
        bound.reschedule(asyncio.get_running_loop().time())  # the bound ends mid-write
        # A timer due later than the bound's: the caller takes the cancel first, however
        # slow the loop, and waits for this write.
        await asyncio.sleep(0.01)
        return await real(*a, **k)

    monkeypatch.setattr(authz, "row_reach", _reach)
    monkeypatch.setattr(grant_claims, "CHANGE_S", change_s)
    monkeypatch.setattr(asyncio, "timeout", _timeout)
    monkeypatch.setattr(module, name, _cut)
    if op == "remove":
        one = await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace=ns, confirm=ns)
        )
        assert one.erasure_id == "era-1"
    else:
        out = await admin.handle_code_repo_remove_all(
            CodeRepoRemoveAllInput(org=ORG, namespace=ns, confirm=repo, namespaces=[ns])
        )
        assert [r.namespace for r in out.removed] == [ns] and out.refused == []
    assert [json.loads(r.scope_value)["namespaces"] for r in plane.sagas] == [[ns]]
    registry = [rows for table, rows in plane.inserted if table == "loom.code_repos"]
    if entry == "page":  # its row went inactive
        assert not plane.registry_active and registry == []
    else:  # an operator entry has no row to deactivate: it gets a removed page row
        assert plane.registry_active
        assert [
            (r["namespace"], r["row_kind"], r["active"], r["created_by"]) for (r,) in registry
        ] == [(ns, "page", False, "alice@x")]
    assert "retired, then: the change to" in caplog.text  # the bound's error, past the write
    assert "did not finish in time" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["remove", "remove_all"])
@pytest.mark.parametrize(("ns", "repo", "entry"), _ENTRIES)
async def test_a_registry_write_that_fails_leaves_the_branch_listed(
    plane, monkeypatch, op: str, ns: str, repo: str, entry: str
) -> None:
    """A registry write that raises did not land: the branch stays listed, to retry, and
    nothing past the write runs: no namespace delete, no erasure."""
    from server.auth import authz

    async def _reach(org: str, ns: str, role: Any = None) -> bool:
        return True

    async def _refused(*a: Any, **k: Any) -> Any:
        raise RuntimeError("insert refused")

    monkeypatch.setattr(authz, "row_reach", _reach)
    monkeypatch.setattr(*_WRITERS[entry], _refused)
    if op == "remove":
        with pytest.raises(RuntimeError, match="insert refused"):
            await admin.handle_code_repo_remove(
                CodeRepoRemoveInput(org=ORG, namespace=ns, confirm=ns)
            )
    else:
        out = await admin.handle_code_repo_remove_all(
            CodeRepoRemoveAllInput(org=ORG, namespace=ns, confirm=repo, namespaces=[ns])
        )
        assert out.removed == []
        # INTERNAL_ERROR: the refused write's RuntimeError, not a refusal before it
        assert [(r.namespace, r.code, r.retired) for r in out.refused] == [
            (ns, "INTERNAL_ERROR", False)
        ]
    assert plane.inserted == [] and plane.sagas == []


@pytest.mark.asyncio
async def test_remove_all_needs_the_repository_name(widgets) -> None:
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_remove_all(_remove_all(confirm="code-widgets"))
    assert ei.value.to_detail()["code"] == "CONFIRM_REQUIRED"
    assert widgets.sagas == [] and widgets.inserted == []


@pytest.mark.asyncio
async def test_remove_all_answers_a_branch_the_caller_does_not_administer_as_missing(
    widgets,
) -> None:
    widgets.allowed = {"code-widgets", "code-widgets-26-1"}
    out = await admin.handle_code_repo_remove_all(_remove_all([*WIDGETS, "code-clickhouse"]))
    assert [r.namespace for r in out.removed] == ["code-widgets-26-1", "code-widgets"]
    # Not retired, and answered as a namespace that is no branch of the repository is.
    assert [r.model_dump() for r in out.refused] == [
        {
            "namespace": ns,
            "branch": "",
            "code": "NOT_A_REPO",
            "message": f"{ns} is not a branch index of acme/widgets",
            "retired": False,
        }
        for ns in ("code-clickhouse", "code-widgets-1-2")
    ]
    assert _erased(widgets) == ["code-widgets-26-1", "code-widgets"]


@pytest.mark.asyncio
async def test_remove_all_retires_only_the_branches_it_was_given(widgets) -> None:
    """The caller may administer more branches than the confirmation named (an org admin
    holds no grant on a colleague's branch): only the named ones are erased."""
    out = await admin.handle_code_repo_remove_all(_remove_all(["code-widgets"]))
    assert [r.namespace for r in out.removed] == ["code-widgets"] and out.refused == []
    assert _erased(widgets) == ["code-widgets"]


@pytest.mark.asyncio
async def test_remove_all_refuses_before_any_write_when_a_role_cannot_be_verified(
    widgets,
) -> None:
    from server.core.errors import BackendUnavailableError

    widgets.allowed = {"?"}
    with pytest.raises(BackendUnavailableError):
        await admin.handle_code_repo_remove_all(_remove_all())
    assert widgets.sagas == [] and widgets.inserted == [] and widgets.executed == []


@pytest.mark.asyncio
async def test_remove_all_reports_a_branch_it_could_not_retire(widgets, monkeypatch) -> None:
    import server.knowledge.app.sources as knowledge_sources

    real = knowledge_sources.deactivate_namespace_sources

    async def _sources(org: str, namespace: str) -> list[str]:
        if namespace == "code-widgets-1-2":
            raise RuntimeError("statement text with a server address")
        return await real(org, namespace)

    monkeypatch.setattr(knowledge_sources, "deactivate_namespace_sources", _sources)
    out = await admin.handle_code_repo_remove_all(_remove_all())
    assert [r.namespace for r in out.removed] == ["code-widgets-26-1", "code-widgets"]
    [refused] = out.refused
    assert (refused.namespace, refused.branch, refused.code) == (
        "code-widgets-1-2",
        "1.2",
        "INTERNAL_ERROR",
    )
    assert "server address" not in refused.message  # an internal error's text stays in the log
    assert not refused.retired  # still listed, to retry


@pytest.mark.asyncio
async def test_remove_all_reports_a_configured_branch_with_self_service_off(
    widgets, monkeypatch
) -> None:
    from server.settings import settings

    # No registry is read, so the page's branches are not listed at all.
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    out = await admin.handle_code_repo_remove_all(
        _remove_all(["code-widgets-26-1"], namespace="code-widgets-26-1")
    )
    assert out.removed == []
    assert [(r.namespace, r.code) for r in out.refused] == [
        ("code-widgets-26-1", "REPO_FROM_CONFIG")
    ]
    assert "code-widgets-26-1" not in _erased(widgets)


@pytest.mark.asyncio
async def test_a_retired_configured_branch_stays_retired_across_a_restart(plane) -> None:
    """The row the removal writes is what a process that starts later reads: the entry
    the configuration still lists is not listed again."""
    await admin.handle_code_repo_remove(
        CodeRepoRemoveInput(org=ORG, namespace="code-clickhouse", confirm="code-clickhouse")
    )
    [row] = [r for t, rows in plane.inserted if t == "loom.code_repos" for r in rows]

    class _Store:  # loom.code_repos after the restart: the removal's row
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "WHERE active OR row_kind = 'page'" in sql
            return [row]

    reg.reset_for_tests()  # a new process: nothing read yet
    with pytest.raises(repos.RegistryUnread):
        repos.configured_repos()
    assert await reg.read_registry(_Store()) is True
    assert repos.repo_for_namespace(ORG, "code-clickhouse") is None
    assert [c.namespace for c in repos.configured_repos()] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [None, {"kind": "memory", "active": True}])
async def test_an_operator_entry_on_a_shared_namespace_is_refused(plane, monkeypatch, row) -> None:
    """A retirement erases its whole namespace: an operator entry listed under a namespace
    Loom did not register for code (one that held agents' memories first, or none yet) is
    refused, and nothing is written or erased."""
    real = plane.query_one

    async def _query_one(sql: str, params: dict[str, Any] | None = None) -> Any:
        if "loom.namespaces" in sql:
            return None if row is None else {"org": ORG, "namespace": "code-clickhouse", **row}
        return await real(sql, params)

    monkeypatch.setattr(plane, "query_one", _query_one)
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_remove(
            CodeRepoRemoveInput(org=ORG, namespace="code-clickhouse", confirm="code-clickhouse")
        )
    assert ei.value.to_detail()["code"] == "REPO_NAMESPACE_SHARED"
    assert plane.inserted == [] and plane.sagas == [] and plane.states == []


def test_the_remove_all_audit_row_names_what_it_retired_and_refused() -> None:
    """A branch retired and not erased is recorded apart from a refused one: it is gone."""
    subject = admin.repo_remove_all_audit_subject(
        CodeRepoRemoveAllInput(
            org=ORG,
            namespace="code-w",
            confirm="acme/w",
            namespaces=["code-w", "code-w-1-2", "code-w-26-1", "code-w-26-2"],
        ),
        {
            "org": ORG,
            "repo": "acme/w",
            "removed": [{"namespace": "code-w-1-2"}, {"namespace": "code-w"}],
            "refused": [
                {"namespace": "code-w-26-1", "retired": False},
                {"namespace": "code-w-26-2", "retired": True},
            ],
        },
    )
    assert subject == {
        "org": ORG,
        "namespace": "code-w",
        "confirm": "acme/w",
        "namespaces": ["code-w", "code-w-1-2", "code-w-26-1", "code-w-26-2"],
        "removed": ["code-w-1-2", "code-w"],
        "retired_not_erased": ["code-w-26-2"],
        "refused": ["code-w-26-1"],
    }


@pytest.mark.asyncio
async def test_remove_all_reports_a_configured_branch_on_a_shared_namespace(
    widgets, monkeypatch
) -> None:
    real = widgets.query_one

    async def _query_one(sql: str, params: dict[str, Any] | None = None) -> Any:
        if "loom.namespaces" in sql and (params or {}).get("ns") == "code-widgets-26-1":
            return {"org": ORG, "namespace": "code-widgets-26-1", "kind": "memory", "active": True}
        return await real(sql, params)

    monkeypatch.setattr(widgets, "query_one", _query_one)
    out = await admin.handle_code_repo_remove_all(_remove_all())
    assert [r.namespace for r in out.removed] == ["code-widgets-1-2", "code-widgets"]
    assert [(r.namespace, r.code) for r in out.refused] == [
        ("code-widgets-26-1", "REPO_NAMESPACE_SHARED")
    ]
    assert _erased(widgets) == ["code-widgets-1-2", "code-widgets"]


@pytest.mark.parametrize("namespaces", [[], ["x"] * 501, ["x" * 129]])
def test_remove_all_bounds_the_namespaces_it_echoes(namespaces) -> None:
    """Each listed name comes back in the answer and the audit row, and one erasure saga
    purges them all."""
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        _remove_all(namespaces)


def test_remove_all_lists_no_more_namespaces_than_one_erasure_takes() -> None:
    from server.erasure.api.erasure import NAMESPACE_LIST_MAX

    assert len(_remove_all(["x"] * NAMESPACE_LIST_MAX).namespaces) == NAMESPACE_LIST_MAX


@pytest.mark.asyncio
async def test_remove_all_reports_every_branch_when_the_erasure_cannot_start(
    widgets, monkeypatch
) -> None:
    import server.erasure.app.saga as erasure_mod

    async def _down(req):
        raise RuntimeError("statement text with a server address")

    monkeypatch.setattr(erasure_mod, "run_erasure_detached", _down)
    out = await admin.handle_code_repo_remove_all(_remove_all())
    # Retired and not erased: each one is reported, none as removed.
    assert out.removed == []
    assert [(r.namespace, r.code) for r in out.refused] == [
        ("code-widgets-26-1", "INTERNAL_ERROR"),
        ("code-widgets-1-2", "INTERNAL_ERROR"),
        ("code-widgets", "INTERNAL_ERROR"),
    ]
    assert all("erasure.request" in r.message and r.retired for r in out.refused)
    assert "server address" not in out.model_dump_json()


@pytest.mark.asyncio
async def test_remove_all_reports_a_retired_branch_whose_erasure_did_not_start(
    widgets, monkeypatch
) -> None:
    """A Loom error that says to retry is not passed on: the branches are retired, so a
    retry cannot reach them, and the answer says to erase them."""
    import server.erasure.app.saga as erasure_mod
    from server.core.errors import BackendUnavailableError

    async def _down(req):
        raise BackendUnavailableError("retry shortly")

    monkeypatch.setattr(erasure_mod, "run_erasure_detached", _down)
    out = await admin.handle_code_repo_remove_all(_remove_all())
    assert out.removed == [] and len(out.refused) == 3
    assert {(r.message, r.retired) for r in out.refused} == {(admin._RETIRED_NOT_ERASED, True)}
    assert "retry shortly" not in out.model_dump_json()


@pytest.mark.asyncio
async def test_remove_all_reports_a_branch_that_failed_after_its_registry_row(
    widgets, monkeypatch
) -> None:
    import server.identity.app.namespace as namespace_mod
    from server.core.errors import BackendUnavailableError

    real = namespace_mod.handle_namespace_delete

    async def _delete(input):
        if input.namespace == "code-widgets-1-2":
            raise BackendUnavailableError("retry shortly")
        return await real(input)

    monkeypatch.setattr(namespace_mod, "handle_namespace_delete", _delete)
    out = await admin.handle_code_repo_remove_all(_remove_all())
    assert [r.namespace for r in out.removed] == ["code-widgets-26-1", "code-widgets"]
    [refused] = out.refused
    assert (refused.namespace, refused.message, refused.retired) == (
        "code-widgets-1-2",
        admin._RETIRED_NOT_ERASED,
        True,
    )
    # Erased by hand: the saga covers only what it retired wholly.
    assert _erased(widgets) == ["code-widgets-26-1", "code-widgets"]
