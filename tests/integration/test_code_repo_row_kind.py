"""The registry statements on ClickHouse: the snapshot read keeps a removed branch a
member added from the page, so an operator entry is never listed for its namespace,
an operator entry's access row is not counted against the org's quota, and a removed
row keeps no fetch token."""

from __future__ import annotations

import dataclasses
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app.index import repo_registry as reg
from server.code.domain.index import repos
from server.code.store.index import CodeRepo
from server.core.paths import MIGRATIONS_DIR
from server.core.repo_base import _default_client
from server.core.schema.journal import split_statements
from server.settings import settings
from tests.integration._resources import unique_org


@pytest.fixture
async def org(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    client = _default_client()
    await client.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    name = unique_org("row-kind")
    try:
        yield name
    finally:
        await client.execute(
            "DELETE FROM loom.code_repos WHERE org = {org:String}", params={"org": name}
        )
        reg.set_registry_repos([], frozenset())  # this test's rows are gone; still read
        await client.disconnect()


def _entry(org: str, namespace: str) -> Any:
    return repos.RepoConfig(
        org=org,
        namespace=namespace,
        repo="it/row-kind",
        git_dir="",
        git_remote="",
        git_branch="main",
        path_prefixes=(),
        github_token="",
    )


async def _add(org: str, namespace: str) -> None:
    await reg.insert_entry(
        org=org,
        namespace=namespace,
        repo="it/row-kind",
        branch=namespace,
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="member",
    )


async def test_a_removed_page_branch_keeps_its_namespace_from_the_operator(org: str) -> None:
    await _add(org, "code-removed")
    assert await CodeRepo().deactivate_code_repo(org, "code-removed")
    await _add(org, "code-live")
    entry = _entry(org, "code-entry")
    await reg.upsert_access(
        entry,
        classification="restricted",
        join_policy="approval",
        created_by="o",
        current=await reg.live_row(entry),
    )
    assert await reg.read_registry()
    read = [c for c in repos.registry_repos() if c.org == org]
    assert {(c.namespace, c.row_kind) for c in read} == {
        ("code-live", "page"),
        ("code-entry", "access"),
    }
    listed = repos._with_registry([_entry(org, "code-removed"), _entry(org, "code-live"), entry])
    assert [(c.namespace, c.source) for c in listed if c.org == org] == [
        ("code-entry", "config"),
        ("code-live", "registry"),
    ]
    # The access row wins for its entry.
    (listed_entry,) = [c for c in listed if c.namespace == "code-entry"]
    assert (listed_entry.classification, listed_entry.access_source) == (
        "restricted",
        "registry",
    )
    assert await reg.active_count(org) == 1  # the access row is not counted


async def test_an_access_change_on_a_page_branch_keeps_every_column(org: str) -> None:
    await _add(org, "code-page")
    before = await CodeRepo().code_repo_row(org, "code-page")
    page = dataclasses.replace(_entry(org, "code-page"), source="registry")
    await reg.upsert_access(
        page,
        classification="restricted",
        join_policy="approval",
        created_by="admin",
        current=await reg.live_row(page),
    )
    after = await CodeRepo().code_repo_row(org, "code-page")
    assert before is not None and after is not None
    changed = {"classification", "join_policy", "created_by", "updated_at", "version"}
    assert {k: v for k, v in after.items() if k not in changed} == {
        k: v for k, v in before.items() if k not in changed
    }
    assert (after["row_kind"], after["classification"], after["created_by"]) == (
        "page",
        "restricted",
        "admin",
    )


async def test_the_registry_answers_only_once_read(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _add(org, "code-page")
    monkeypatch.setattr(repos, "_registry_loaded", False)
    with pytest.raises(repos.RegistryUnread):
        repos.configured_repos()
    # A failed read leaves it unread.
    with monkeypatch.context() as m:

        async def _down(self: CodeRepo) -> list[dict[str, Any]]:
            raise ConnectionError("down")

        m.setattr(CodeRepo, "registry_rows", _down)
        assert not await reg.read_registry()
    with pytest.raises(repos.RegistryUnread):
        repos.configured_repos()
    assert await reg.read_registry()
    assert (org, "code-page") in {(c.org, c.namespace) for c in repos.configured_repos()}


async def test_an_operator_entry_over_an_inactive_access_row_writes_a_fresh_one(org: str) -> None:
    # The entry's own token stays in the configuration, never in the access row.
    entry = dataclasses.replace(_entry(org, "code-entry"), github_token="entry-token")
    await reg.upsert_access(
        entry, classification="restricted", join_policy="approval", created_by="o", current=None
    )
    assert await CodeRepo().deactivate_code_repo(org, "code-entry")
    assert await reg.live_row(entry) is None
    await reg.upsert_access(
        entry, classification="standard", join_policy="open", created_by="o", current=None
    )
    row = await CodeRepo().code_repo_row(org, "code-entry")
    assert row is not None
    stamps = {"created_at", "updated_at", "version"}
    assert {k: v for k, v in row.items() if k not in stamps} == {
        "org": org,
        "namespace": "code-entry",
        "repo": "it/row-kind",
        "git_remote": "https://github.com/it/row-kind.git",
        "git_branch": "main",
        "path_prefixes": [],
        "exclude": [],
        "classification": "standard",
        "join_policy": "open",
        "github_token_enc": "",
        "created_by": "o",
        "active": True,
        "exclude_generated": False,
        "scip_producer": "",
        "row_kind": "access",
        "git_proxy_identity": "",
        "base_namespace": "",
        "embed_exclude": [],
        "forge": "",
        "depends_on": [],
        "scip_extra_producers": [],
        "scip_ts_projects": [],
        "include_contrib": 0,
        "include_contrib_paths": [],
        "ignore_file": None,
    }


async def test_a_page_branch_keeps_its_git_proxy_identity_until_it_is_removed(org: str) -> None:
    """The identity an add stored is read back with the entry, survives an access
    change (which copies the row whole) and reads empty once the branch is removed."""
    await reg.insert_entry(
        org=org,
        namespace="code-proxied",
        repo="it/row-kind",
        branch="main",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="platform",
        git_proxy_identity="acme.widgets-indexer",
    )
    await _add(org, "code-plain")
    row = await CodeRepo().code_repo_row(org, "code-proxied")
    assert row is not None and row["git_proxy_identity"] == "acme.widgets-indexer"
    proxied = dataclasses.replace(_entry(org, "code-proxied"), source="registry")
    await reg.upsert_access(
        proxied,
        classification="restricted",
        join_policy="approval",
        created_by="admin",
        current=await reg.live_row(proxied),
    )
    assert await reg.read_registry()
    read = {c.namespace: c for c in repos.registry_repos() if c.org == org}
    assert read["code-proxied"].git_proxy_identity == "acme.widgets-indexer"
    assert read["code-proxied"].classification == "restricted"
    assert read["code-plain"].git_proxy_identity == ""
    assert await CodeRepo().deactivate_code_repo(org, "code-proxied")
    rows = {r["namespace"]: r for r in await CodeRepo().registry_rows() if r["org"] == org}
    assert (rows["code-proxied"]["active"], rows["code-proxied"]["git_proxy_identity"]) == (
        False,
        "",
    )


async def test_a_branch_keeps_the_namespace_it_was_added_from_until_it_is_removed(org: str) -> None:
    """The base an add stored is read back as the entry's vector source, survives an
    access change (which copies the row whole, as the previous build does) and reads
    empty once the branch is removed; a row written without the column has none."""
    await reg.insert_entry(
        org=org,
        namespace="code-release",
        repo="it/row-kind",
        branch="release/1.2",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="admin",
        base_namespace="code-main",
    )
    await _add(org, "code-main")
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    # What a build without the column writes: the key is absent from the row.
    await CodeRepo().insert_code_repo_row(
        {
            "org": org,
            "namespace": "code-old",
            "repo": "it/row-kind",
            "git_remote": "https://github.com/it/row-kind.git",
            "git_branch": "old",
            "row_kind": "page",
            "created_by": "member",
            "created_at": now,
            "updated_at": now,
        }
    )
    row = await CodeRepo().code_repo_row(org, "code-release")
    assert row is not None and row["base_namespace"] == "code-main"
    release = dataclasses.replace(_entry(org, "code-release"), source="registry")
    await reg.upsert_access(
        release,
        classification="restricted",
        join_policy="approval",
        created_by="admin",
        current=await reg.live_row(release),
    )
    assert await reg.read_registry()
    read = {c.namespace: c for c in repos.registry_repos() if c.org == org}
    assert read["code-release"].embed_reuse_from == "code-main"
    assert read["code-release"].classification == "restricted"
    assert read["code-main"].embed_reuse_from == ""
    assert read["code-old"].embed_reuse_from == ""
    assert await CodeRepo().deactivate_code_repo(org, "code-release")
    rows = {r["namespace"]: r for r in await CodeRepo().registry_rows() if r["org"] == org}
    assert (rows["code-release"]["active"], rows["code-release"]["base_namespace"]) == (False, "")


async def test_a_removed_branch_keeps_every_column_but_its_fetch_token(org: str) -> None:
    """The stored head of a removed branch holds no sealed token, not only the snapshot
    read of it; every other column is mirrored."""
    await reg.insert_entry(
        org=org,
        namespace="code-private",
        repo="it/row-kind",
        branch="main",
        classification="standard",
        join_policy="open",
        github_token="ghp-example-token",
        path_prefixes=["src/"],
        exclude=["vendor/"],
        created_by="member",
    )
    before = await CodeRepo().code_repo_row(org, "code-private")
    assert before is not None and before["github_token_enc"]
    assert reg.decrypt_token(before["github_token_enc"]) == "ghp-example-token"
    assert await CodeRepo().deactivate_code_repo(org, "code-private")
    after = await CodeRepo().code_repo_row(org, "code-private")
    assert after is not None
    changed = {"active", "github_token_enc", "updated_at", "version"}
    assert {k: v for k, v in after.items() if k not in changed} == {
        k: v for k, v in before.items() if k not in changed
    }
    assert (after["active"], after["github_token_enc"]) == (False, "")
    assert after["version"] > before["version"]


_REMOVED_TOKENS = MIGRATIONS_DIR / "264_code_repo_removed_tokens.sql"


@pytest.fixture
async def registry_copy(org: str) -> AsyncIterator[str]:
    """An empty table shaped as `loom.code_repos`, in a database of its own: the migration
    rewrites every removed row of the table it runs on, so on the shared table it would
    rewrite the rows of a test running alongside."""
    client = _default_client()
    db = f"it_repo_tokens_{os.urandom(4).hex()}"
    await client.execute(f"CREATE DATABASE {db}")
    try:
        await client.execute(f"CREATE TABLE {db}.code_repos AS loom.code_repos")
        yield f"{db}.code_repos"
    finally:
        await client.execute(f"DROP DATABASE IF EXISTS {db} SYNC")


async def test_the_migration_clears_the_token_a_removed_row_still_holds(
    org: str, registry_copy: str
) -> None:
    """A row removed before the retirement cleared the token gets a version just above
    its own without it; an active row keeps its token, and a rerun writes nothing."""
    client = _default_client()
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    shared = {
        "org": org,
        "repo": "it/row-kind",
        "git_remote": "https://github.com/it/row-kind.git",
        "git_branch": "main",
        "row_kind": "page",
        "created_by": "member",
        "created_at": now,
        "updated_at": now,
        "version": 10,
    }
    await client.insert(
        registry_copy,
        [
            {**shared, "namespace": namespace, "active": active, "github_token_enc": "sealed"}
            for namespace, active in (("code-removed", False), ("code-live", True))
        ],
    )

    async def head(namespace: str) -> dict[str, Any]:
        row = await client.query_one(
            f"SELECT * FROM {registry_copy} FINAL WHERE namespace = {{ns:String}}",
            {"ns": namespace},
        )
        assert row is not None
        return row

    removed = await head("code-removed")
    assert removed["github_token_enc"] == "sealed"
    statements = [
        s.replace("loom.code_repos", registry_copy)
        for s in split_statements(_REMOVED_TOKENS.read_text())
    ]
    for _ in range(2):  # the runner runs a file again when it did not finish
        for statement in statements:
            await client.execute(statement)
        assert await head("code-removed") == {**removed, "github_token_enc": "", "version": 11}
        live = await head("code-live")
        assert (live["active"], live["github_token_enc"], live["version"]) == (True, "sealed", 10)


async def test_a_reseal_clears_a_removed_rows_token_and_seals_an_active_rows_again(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No build reads a removed row's token, so where an older build's removal left one,
    `loom secrets reseal` writes it empty instead of sealing it again under the new root.
    An active row's token is sealed again."""
    from server.cli import secrets

    monkeypatch.setattr(settings, "jwt_secret", "old-root-secret")
    stale = reg.encrypt_token("ghp-example-token")
    monkeypatch.setattr(settings, "jwt_secret", "new-root-secret")
    monkeypatch.setattr(settings, "jwt_secret_previous", "old-root-secret")
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    for namespace, active in (("code-removed", False), ("code-live", True)):
        await CodeRepo().insert_code_repo_row(
            {
                "org": org,
                "namespace": namespace,
                "repo": "it/row-kind",
                "git_remote": "https://github.com/it/row-kind.git",
                "git_branch": "main",
                "github_token_enc": stale,
                "row_kind": "page",
                "created_by": "member",
                "active": active,
                "created_at": now,
                "updated_at": now,
                "version": 10,
            }
        )
    removed = await CodeRepo().code_repo_row(org, "code-removed")
    assert removed is not None

    async def _nothing(ch: Any) -> None:
        return None

    # The registry's entry alone; the root record and model changes are another test's.
    monkeypatch.setattr(secrets, "SEALED", [s for s in secrets.SEALED if s[0] == "loom.code_repos"])
    monkeypatch.setattr(secrets, "_check_previous", _nothing)
    monkeypatch.setattr(secrets, "_refuse_pending_model_change", _nothing)
    counts, _, _ = await secrets.reseal_all(_default_client(), dry_run=False)
    # Only this test's rows open with its previous root: both are written.
    assert counts == {"loom.code_repos.github_token_enc": 2}
    live = await CodeRepo().code_repo_row(org, "code-live")
    assert live is not None
    assert live["version"] == 11 and live["github_token_enc"] != stale
    monkeypatch.setattr(settings, "jwt_secret_previous", "")
    assert reg.decrypt_token(live["github_token_enc"]) == "ghp-example-token"
    cleared = await CodeRepo().code_repo_row(org, "code-removed")
    assert cleared == {**removed, "github_token_enc": "", "version": 11}
