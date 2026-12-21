"""`code.repos` with `repo=owner/name` answers with that
repository's entries only, filtered before the status prefetch, and the key
(`repo_slug`) is the last two parts of the registry's reduction of a name or a
URL: one owner/name for each spelling of a repository. Each of its rows says
who can turn the trunk's documents on."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import server.auth.authz as authz
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app import index_status
from server.code.app import repos as repos_mod
from server.code.app.repos import repo_slug
from server.code.domain.index import repo_documents
from server.code.domain.index.repo_documents import DEFAULT_AUTO_ANCHOR_EXCLUDE
from server.knowledge.domain import mark_notes
from server.operations.base import Role
from tests.unit.code_fixtures import repo_config

ORG = "clickhouse"
_CHECK_AUTHORIZED = authz.check_authorized  # before a fixture replaces it


def _cfg(ns: str, repo: str):
    return repo_config(
        org=ORG,
        namespace=ns,
        repo=repo,
        git_remote=f"https://github.com/{repo}.git",  # its files' documents have an address
        git_branch="master",
        classification="standard",
        org_readable=True,
    )


@pytest.fixture
def plane(monkeypatch):
    import server.code.domain.index.repos as repos

    entries = [
        _cfg("code-clickhouse", "ClickHouse/ClickHouse"),
        _cfg("code-example-private", "ClickHouse/example-private"),
        _cfg("code-example-private-26-9", "ClickHouse/example-private"),
        _cfg("code-loom", "ClickHouse/loom"),
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(index_status, "require_code_intel", lambda: None)

    async def _refresh():
        return None

    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", _refresh)
    warmed: list[str] = []

    async def _status(cfg):
        warmed.append(cfg.namespace)
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=0,
            scip_py_lag=0,
            tier_health=[],
            state={},
            last_refresh_at="",
            counts={},
            chunks_total=0,
            chunks_embedded=0,
            embedding_coverage=0.0,
        )

    monkeypatch.setattr(index_status, "_repo_status", _status)
    index_status.reset_repo_status_cache()

    async def _allow(auth, role, org=None, namespace=None, **_kw):
        return None

    monkeypatch.setattr(authz, "check_authorized", _allow)

    async def _state(auth):
        return repos_mod._DirectoryState({}, {}, {}, {}, None)

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    nc.reset()
    set_current_auth(
        AuthInfo(
            subject="sa:x",
            org=ORG,
            namespaces=("jdoe",),
            roles=(Role.VIEWER,),
            is_service_account=True,
        )
    )
    yield warmed
    nc.reset()
    set_current_auth(None)


def test_repo_slug_reduces_a_name_and_a_url_to_one_owner_name() -> None:
    for raw in (
        "ClickHouse/example-private",
        "git@github.com:ClickHouse/example-private.git",
        "https://github.com/ClickHouse/example-private.git",
        "https://github.com/ClickHouse/example-private/",
        "ssh://git@github.com/ClickHouse/example-private",
    ):
        assert repo_slug(raw) == "clickhouse/example-private", raw
    assert repo_slug("") == ""
    assert repo_slug("loom") == ""
    assert repo_slug(None) == ""  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_repo_filter_returns_that_repository_only_and_warms_only_it(plane) -> None:
    from server.code.api.models_repos import CodeReposInput

    out = await repos_mod.handle_code_repos(
        CodeReposInput(org=ORG, repo="clickhouse/example-private")
    )
    assert [r.namespace for r in out.repos] == [
        "code-example-private",
        "code-example-private-26-9",
    ]
    assert sorted(plane) == ["code-example-private", "code-example-private-26-9"]


@pytest.mark.asyncio
async def test_repo_filter_accepts_the_origin_url_form_and_an_unknown_repo_is_empty(plane) -> None:
    from server.code.api.models_repos import CodeReposInput

    out = await repos_mod.handle_code_repos(
        CodeReposInput(org=ORG, repo="git@github.com:ClickHouse/example-private.git")
    )
    assert len(out.repos) == 2
    index_status.reset_repo_status_cache()
    plane.clear()
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo="someone/else"))
    assert out.repos == [] and plane == []


@pytest.mark.asyncio
async def test_no_repo_keeps_the_full_listing(plane) -> None:
    from server.code.api.models_repos import CodeReposInput

    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    assert len(out.repos) == 4


@pytest.mark.asyncio
async def test_a_url_with_a_host_alone_keeps_the_full_listing(plane) -> None:
    """A URL with a host alone names no candidate, as a bare name names none: the answer
    is the listing of every repository the caller may see."""
    from server.code.api.models_repos import CodeReposInput

    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo="https://git.example"))
    assert len(out.repos) == 4


def _add_entry(monkeypatch, namespace: str, repo: str, git_remote: str) -> None:
    """The registry of `plane` holds one more entry, of the repository `repo` fetched
    from `git_remote`."""
    import server.code.domain.index.repos as repos

    more = repo_config(
        org=ORG,
        namespace=namespace,
        repo=repo,
        git_remote=git_remote,
        git_branch="main",
        classification="standard",
        org_readable=True,
    )
    entries = [*repos.configured_repos(), more]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)


@pytest.mark.parametrize(
    "configured",
    [
        "https://git.example:8443/api.git",
        "ssh://git@git.example:2222/api.git",
        "git@git.example:api.git",
    ],
)
@pytest.mark.asyncio
async def test_an_entry_configured_by_a_url_with_a_path_of_one_part_is_answered_by_its_names(
    plane, monkeypatch, configured: str
) -> None:
    """Fails when the handler does not answer the row of an entry whose `repo` is a URL
    with a port or a login and a path of one part for a request that names it by its
    host and name, in any letter case, or by that URL, or answers the row for a port
    and the name."""
    from server.code.api.models_repos import CodeReposInput

    _add_entry(monkeypatch, "code-api", configured, configured)
    for name in ("git.example/api", "Git.Example/Api.git", configured):
        index_status.reset_repo_status_cache()
        out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo=name))
        assert [r.namespace for r in out.repos] == ["code-api"], name
        out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repos=[name]))
        assert [(r.namespace, r.checkout_slug) for r in out.repos] == [
            ("code-api", "git.example/api")
        ], name
    for name in ("8443/api", "2222/api"):
        out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo=name))
        assert out.repos == [], name


@pytest.mark.asyncio
async def test_an_entry_whose_owner_holds_an_at_sign_is_answered_by_its_key(
    plane, monkeypatch
) -> None:
    """Fails when the handler does not answer the row of an entry whose owner part
    holds an `@` for a request that names it by its key, the owner/name it is listed
    under, as `repo` or as a candidate of `repos`, or answers the row for the
    owner/name that follows the `@`."""
    from server.code.api.models_repos import CodeReposInput

    remote = "https://git.example/acme@corp/api.git"
    _add_entry(monkeypatch, "code-api", "git.example/acme@corp/api", remote)
    key = repo_slug(remote)
    assert key == "acme@corp/api"
    for name in (key, "git.example/acme@corp/api", remote):
        index_status.reset_repo_status_cache()
        out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo=name))
        assert [r.namespace for r in out.repos] == ["code-api"], name
        out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repos=[name]))
        assert [(r.namespace, r.checkout_slug) for r in out.repos] == [("code-api", key)], name
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo="corp/api"))
    assert out.repos == []


@pytest.mark.asyncio
async def test_the_listing_says_whether_the_page_manages_repositories(plane, monkeypatch) -> None:
    """The dashboard offers a configured entry's retirement only where `code.repo.remove`
    takes it: with self-service off it refuses one with REPO_FROM_CONFIG."""
    from server.code.api.models_repos import CodeReposInput
    from server.settings import settings

    assert (await repos_mod.handle_code_repos(CodeReposInput(org=ORG))).self_service is True
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    assert (await repos_mod.handle_code_repos(CodeReposInput(org=ORG))).self_service is False


@pytest.mark.asyncio
async def test_a_field_list_without_the_newer_row_fields_still_gets_them(plane) -> None:
    """A client does not name `tier_health`, `groups`, `default_branch`, `documents` or
    `pr_decisions`: a replica of a build before the field would refuse it during a rolling
    upgrade. The server sends all five anyway."""
    from server.code.api.models_repos import CodeReposInput

    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, fields=["org"]))
    row = out.model_dump()["repos"][0]
    assert set(row) == {
        "org",
        "namespace",
        "tier_health",
        "groups",
        "default_branch",
        "documents",
        "pr_decisions",
    }
    # a repository whose option was never set
    assert row["documents"] == {
        "enabled": False,
        "paths": ["**/*.md"],
        "link_template": "",
        "namespace": "code-clickhouse",
        "count": 0,
        "head": "",
        "left_out": 0,
        "auto_anchors": True,
        "auto_anchor_exclude": list(DEFAULT_AUTO_ANCHOR_EXCLUDE),
        "body_marks": "demote",
        "repo_id": repo_documents.repo_id("https://github.com/ClickHouse/ClickHouse.git", ""),
        "can_enable": True,
        "notice": mark_notes.documents_off_notice("code-clickhouse", can_enable=True),
        "enable_effects": mark_notes.documents_enable_effects("code-clickhouse"),
        "collection": "",
        "link_strip_prefix": "",
        "link_extension": "keep",
        "link_index_names": [],
        "path_tag_segments": 0,
        "unavailable": "",
        "leaving": False,
    }


@pytest.mark.asyncio
async def test_every_rows_documents_say_whether_set_documents_admits_the_caller(
    plane, monkeypatch
) -> None:
    """`can_enable` and the notice follow the gate code.repo.set_documents takes, admin on
    the trunk, on a branch row too, with the grant the listing read handed in, asked once
    for both rows."""
    from server.code.api.models_repos import CodeReposInput

    trunk = _cfg("code-example-private", "ClickHouse/example-private")
    rid = repo_documents.repo_id(trunk.git_remote, trunk.repo)
    ask = (
        "Ask an admin of code-example-private to run loom docs enable --repo code-example-private."
    )
    run = "Run loom docs enable --repo code-example-private in your terminal."

    async def _state(auth):
        held = {(ORG, "code-example-private"): "writer"}
        return repos_mod._DirectoryState({}, {}, {}, held, set())

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    for admin_of, can, tail in (
        ("code-example-private-26-9", False, ask),
        (trunk.namespace, True, run),
    ):
        asked: list[tuple[str | None, object]] = []

        async def _gate(
            auth, role, org=None, namespace=None, *, admin_of=admin_of, asked=asked, **kw
        ):
            if role is Role.ADMIN:
                asked.append((namespace, kw.get("known_grant")))
                if namespace != admin_of:
                    raise PermissionError("admin required")

        monkeypatch.setattr(authz, "check_authorized", _gate)
        index_status.reset_repo_status_cache()
        out = await repos_mod.handle_code_repos(
            CodeReposInput(org=ORG, repo="clickhouse/example-private")
        )
        assert len(out.repos) == 2
        for row in out.repos:
            assert row.documents is not None and row.documents.repo_id == rid
            assert row.documents.can_enable is can, (admin_of, row.namespace)
            assert row.documents.notice.endswith(tail), (admin_of, row.namespace)
        assert asked == [(trunk.namespace, Role.WRITER)]


@pytest.mark.asyncio
async def test_with_auth_off_every_caller_can_turn_documents_on(plane, monkeypatch) -> None:
    from server.code.api.models_repos import CodeReposInput

    monkeypatch.setattr(authz, "check_authorized", _CHECK_AUTHORIZED)
    set_current_auth(None)
    out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG, repo="clickhouse/loom"))
    (row,) = out.repos
    assert row.documents is not None and row.documents.can_enable is True
    assert row.documents.notice.endswith("Run loom docs enable --repo code-loom in your terminal.")
