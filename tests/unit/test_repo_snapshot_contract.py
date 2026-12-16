"""Before the self-service registry's first read, which operator entries a namespace
added from the page skips is not known: `configured_repos()` refuses, and only the
modules that decide access read the configuration through `config_entries()`, where no
operator entry is org-readable yet. A reader that goes round either fails here."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from server.code.domain.index import repos
from server.settings import settings

SERVER = Path(__file__).resolve().parents[2] / "server"

# What decides access: a namespace's kind and classification, whether it is a code entry.
CONFIG_ENTRY_READERS = {
    "identity/app/directory.py",
    "identity/app/namespace_classification.py",
    "identity/app/namespace_kinds.py",
    "identity/app/token_grants.py",
    # Whether a revoke on a never-read process must read the registry and fan out.
    "code/app/index/maintainers.py",
    # The restricted namespaces a SQL surface grant may not reach.
    "insights/app/sql_access.py",
}
# The snapshot's internals and the raw configuration: only repos.py reads them.
INTERNALS = {
    "_configured_from_env",
    "_operator_entries",
    "_configured_entries",
    "_with_registry",
    "_registry_repos",
    "_page_namespaces",
}


def _modules() -> list[tuple[str, ast.Module]]:
    return [
        (str(p.relative_to(SERVER)), ast.parse(p.read_text(), str(p)))
        for p in sorted(SERVER.rglob("*.py"))
    ]


def _names(tree: ast.Module) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            out.add(node.id)
        elif isinstance(node, ast.Attribute):
            out.add(node.attr)
        elif isinstance(node, ast.alias):
            out.add(node.name)
    return out


def test_only_the_access_deciding_modules_read_config_entries() -> None:
    readers = {
        path
        for path, tree in _modules()
        if path != "code/domain/index/repos.py"
        and {"config_entries", "config_entry"} & _names(tree)
    }
    assert readers <= CONFIG_ENTRY_READERS, sorted(readers - CONFIG_ENTRY_READERS)


def test_only_the_registry_and_the_add_read_the_raw_registry_snapshot() -> None:
    # `registry_repos()` holds access rows and is not gated on the first read.
    readers = {
        path
        for path, tree in _modules()
        if path != "code/domain/index/repos.py" and "registry_repos" in _names(tree)
    }
    assert readers <= {"code/app/index/repo_registry.py", "code/app/repo_admin.py"}, readers


def test_only_the_request_gate_records_its_refusal_of_the_default_namespace() -> None:
    # The handler trusts it: another writer could clear the gate's refusal.
    writers = {
        path
        for path, tree in _modules()
        if path != "code/app/common.py" and "note_gate_default_refused" in _names(tree)
    }
    assert writers == {"transport/gates.py"}, writers


def _reads_code_namespace_setting(tree: ast.Module) -> bool:
    """`settings.code_namespace` read as an attribute or through getattr, on the
    settings object as `from server.settings import settings` binds it (aliased
    too). Not a rebinding, a module-qualified `x.settings`, or a dump of the model:
    no module reads it so, and a review catches a new one."""
    names = {"settings"} | {
        a.asname
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.module == "server.settings"
        for a in n.names
        if a.name == "settings" and a.asname
    }
    for n in ast.walk(tree):
        if (
            isinstance(n, ast.Attribute)
            and n.attr == "code_namespace"
            and isinstance(n.value, ast.Name)
            and n.value.id in names
        ):
            return True
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "getattr"
            and len(n.args) >= 2
            and isinstance(n.args[0], ast.Name)
            and n.args[0].id in names
            and isinstance(n.args[1], ast.Constant)
            and n.args[1].value == "code_namespace"
        ):
            return True
    return False


def test_only_repos_reads_the_default_code_namespace_setting() -> None:
    # Everything else defaults through `repos.default_code_namespace`, which refuses a
    # namespace a member added from the page. The CLI only names it in an exit message.
    readers = {
        path
        for path, tree in _modules()
        if not path.startswith("settings/") and _reads_code_namespace_setting(tree)
    }
    assert readers <= {"code/domain/index/repos.py", "cli/code_run.py"}, readers
    probe = ast.parse(
        "from server.settings import settings as s\nx = getattr(s, 'code_namespace')\n"
    )
    assert _reads_code_namespace_setting(probe)


def _reads_raw_configuration(tree: ast.Module) -> bool:
    """The settings that locate the operator's repositories and the scalar entry's mirror,
    branch and repository, read raw: one of those names or `_scalar_repo`, an attribute
    read of `code_repo` (which also names local variables), or a getattr of any of them
    by a literal name."""
    raw = {"code_repos_json", "code_git_dir", "code_git_branch", "code_git_remote", "_scalar_repo"}
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and n.attr == "code_repo":
            return True
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "getattr"
            and len(n.args) >= 2
            and isinstance(n.args[1], ast.Constant)
            and n.args[1].value in raw | {"code_repo"}
        ):
            return True
    return bool(raw & _names(tree))


def test_no_module_reads_the_snapshot_or_the_raw_configuration_around_the_accessors() -> None:
    bypass = {
        path: sorted(INTERNALS & _names(tree))
        for path, tree in _modules()
        if path != "code/domain/index/repos.py" and INTERNALS & _names(tree)
    }
    assert bypass == {}
    raw = {
        path
        for path, tree in _modules()
        if _reads_raw_configuration(tree)
        and not path.startswith(("settings/", "code/domain/index/repos.py"))
    }
    assert raw == set()
    for read in (
        "settings.code_git_branch",
        "settings.code_repo",
        "getattr(settings, 'code_git_remote')",
        "getattr(settings, 'code_repo', '')",
    ):
        assert _reads_raw_configuration(ast.parse(f"x = {read}\n")), read
    assert not _reads_raw_configuration(ast.parse("code_repo = CodeRepo()\nf(code_repo)\n"))


def test_the_accessors_refuse_until_the_registry_is_read(monkeypatch) -> None:
    entry = repos.RepoConfig(
        org="o",
        namespace="code-x",
        repo="o/x",
        git_dir="",
        git_remote="",
        git_branch="main",
        path_prefixes=(),
        github_token="",
        org_readable=True,
    )
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_configured_from_env", lambda _config, _errors: [entry])
    monkeypatch.setattr(repos, "registry_repos", lambda: [])
    monkeypatch.setattr(repos, "_registry_loaded", False)
    with pytest.raises(repos.RegistryUnread):
        repos.configured_repos()
    with pytest.raises(repos.RegistryUnread):
        repos.repo_for_namespace("o", "code-x")
    (listed,) = repos.config_entries()
    assert listed.namespace == "code-x" and listed.org_readable is False
    monkeypatch.setattr(repos, "_registry_loaded", True)
    assert repos.configured_repos() == [entry]
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    assert repos.configured_repos() == [entry]  # no registry to wait for


@pytest.mark.asyncio
async def test_a_memory_read_answers_without_links_while_the_registry_is_unread(
    monkeypatch,
) -> None:
    from server.memory.app import code_link_reads

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    memory = {"namespace": "n", "mid": "m", "tags": []}
    assert await code_link_reads.links_of("o", memory) == []


@pytest.mark.asyncio
async def test_the_mirrors_health_block_names_an_unread_registry(monkeypatch) -> None:
    from server import health

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    monkeypatch.setattr("server.code.app.index.mirrors.history_enabled", lambda: True)
    assert await health._mirrors_block() == {"registry": "unread"}


def test_the_doctor_reads_the_registry_before_its_mirror_checks(monkeypatch) -> None:
    # The mirror checks list the configured entries, which refuse until that read.
    from server.cli import doctor
    from server.code.app.index import mirrors

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    monkeypatch.setattr(repos, "_registry_repos", repos._registry_repos)
    monkeypatch.setattr(repos, "_registry_namespaces", repos._registry_namespaces)
    monkeypatch.setattr(repos, "_page_namespaces", repos._page_namespaces)
    monkeypatch.setattr(
        doctor, "_read_code_registry", lambda: repos.set_registry_repos([], frozenset())
    )
    monkeypatch.setattr(
        mirrors, "doctor_checks", lambda: [("ok", "PASS", str(len(repos.configured_repos())))]
    )
    assert doctor._code_mirror_checks() == [("ok", "PASS", "0")]


@pytest.mark.asyncio
async def test_memory_for_file_answers_without_links_while_the_registry_is_unread(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from server.memory.app import for_file

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    call = SimpleNamespace(org="o", extra_namespaces=["code-x"], tags=["repo:o/x"])
    assert await for_file._linked(call, "src/a.py", ["n"]) is None


@pytest.mark.asyncio
async def test_a_scoped_search_and_tracker_bindings_answer_while_the_registry_is_unread(
    monkeypatch,
) -> None:
    from server.code.app import repo_scope
    from server.tracker.app import binding

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    assert await repo_scope.readable_repo_namespace("o", "code-x") == ""
    assert binding.operator_repositories() == frozenset()


@pytest.mark.asyncio
async def test_a_service_account_bound_to_repositories_is_not_minted_while_unread(
    monkeypatch,
) -> None:
    # Its bound tracker grants come from the operator repositories, not known yet.
    from server.identity.app import me_service_accounts, namespace_kinds

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)

    async def kinds(org: str) -> dict[str, str]:
        # code-x is a branch added from the page: its directory row says code
        return {"code-x": "code", "team-kb": "memory"}

    monkeypatch.setattr(namespace_kinds, "kind_map", kinds)
    with pytest.raises(repos.RegistryUnread):
        await me_service_accounts._bound_trackers("o", "s", object(), ["code-x"])  # type: ignore[arg-type]
    # An operator entry: its bound trackers are not known until the read either.
    monkeypatch.setattr(
        repos, "config_entry", lambda org, ns: object() if ns == "code-op" else None
    )
    with pytest.raises(repos.RegistryUnread):
        await me_service_accounts._bound_trackers("o", "s", object(), ["code-op"])  # type: ignore[arg-type]
    # A name whose kind is not known (a directory read that fell back) refuses too.
    with pytest.raises(repos.RegistryUnread):
        await me_service_accounts._bound_trackers("o", "s", object(), ["code-new"])  # type: ignore[arg-type]
    assert await me_service_accounts._bound_trackers("o", "s", object(), []) == []  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_the_link_recheck_reads_nothing_while_the_registry_is_unread(monkeypatch) -> None:
    from server.memory.app import code_link_pass, code_link_recheck

    async def no_read() -> list[tuple[str, str]]:
        raise AssertionError("no repository is read")

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    monkeypatch.setattr(code_link_recheck.store, "code_namespaces", no_read)
    await code_link_recheck.recheck_all(code_link_pass.PassResult())


@pytest.mark.asyncio
async def test_a_source_sync_retires_removed_sources_while_the_registry_is_unread(
    monkeypatch,
) -> None:
    from contextlib import asynccontextmanager

    from server.knowledge.app import source_sync
    from server.knowledge.domain.sources import KnowledgeSource

    src = KnowledgeSource("o", "code-x", "docs", "gdrive", "source-id")
    retired: list[str] = []

    async def active() -> list[object]:
        return [src]

    async def pending() -> list[object]:
        return [src]

    async def inactive(_pairs: object) -> set[object]:
        return set()

    @asynccontextmanager
    async def turn(_src: object):  # type: ignore[no-untyped-def]
        yield None

    async def retire_all(s: object, _run: object, _result: object) -> None:
        retired.append(s.name)  # type: ignore[attr-defined]

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    monkeypatch.setattr(source_sync.store, "all_active_sources", active)
    monkeypatch.setattr(source_sync.store, "pending_delete_sources", pending)
    monkeypatch.setattr(source_sync.store, "inactive_namespaces", inactive)
    monkeypatch.setattr(source_sync, "_source_turn", turn)
    monkeypatch.setattr(source_sync, "_retire_all", retire_all)
    # The pass reads the code registry for repository tags and refuses, after the retirement.
    with pytest.raises(repos.RegistryUnread):
        await source_sync.run_sync()
    assert retired == ["docs"]


def test_a_name_whose_cached_directory_row_is_restricted_is_not_suggested(monkeypatch) -> None:
    from server.identity.app import namespace_classification
    from server.transport import namespace_resolve

    entry = repos.RepoConfig(
        org="o",
        namespace="code-x",
        repo="o/x",
        git_dir="",
        git_remote="",
        git_branch="main",
        path_prefixes=(),
        github_token="",
    )
    monkeypatch.setattr(repos, "configured_repos", lambda: [entry])
    monkeypatch.setattr(namespace_classification, "_closed", {"o": frozenset()})
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda org, ns: True)
    assert "code-x" not in namespace_resolve.suggestable("o", lambda org, ns: False)
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda org, ns: False)
    assert "code-x" in namespace_resolve.suggestable("o", lambda org, ns: False)


@pytest.mark.asyncio
async def test_a_refused_plane_call_is_not_told_the_namespace_is_unknown_while_unread(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from server.transport import access_refusal, mcp_auth

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    monkeypatch.setattr(access_refusal, "is_plane_tool", lambda name: True)
    auth = SimpleNamespace(org="o", can_access=lambda org, ns: False)
    assert await mcp_auth._plane_namespace("loom_code_search", auth, "code-x", "o") == (None, False)
    # A tracker tool naming a code namespace too (a tracker typo still resolves).
    assert await mcp_auth._plane_namespace("loom_tracker_search", auth, "code-x", "o") == (
        None,
        False,
    )


@pytest.mark.asyncio
async def test_a_restricted_token_mint_refuses_a_name_of_unknown_kind_while_unread(
    monkeypatch,
) -> None:
    # A page branch the directory read missed would otherwise get a writer grant.
    from server.identity.app import namespace_classification, namespace_kinds, token_grants

    written: list[object] = []

    async def kinds(org: str) -> dict[str, str]:
        return {"team-kb": "memory"}  # the directory read fell back: code-x unknown

    async def restricted(org: str, ns: str) -> bool:
        return True

    async def insert(rows: list[object]) -> None:
        written.extend(rows)

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    monkeypatch.setattr(namespace_kinds, "kind_map", kinds)
    monkeypatch.setattr(namespace_classification, "is_restricted", restricted)
    monkeypatch.setattr(token_grants.grants_repo, "insert_rows", insert)
    # The mints call this before they save the token; it refuses then.
    with pytest.raises(repos.RegistryUnread):
        await token_grants.code_namespace_predicate("o", ["code-x"])
    assert written == []
    is_code = await token_grants.code_namespace_predicate("o", ["team-kb"])
    assert await token_grants.grant_restricted_to_token(
        "o", "sa", "me", {"team-kb": "writer"}, is_code_namespace=is_code, is_restricted=restricted
    ) == ["team-kb"]
