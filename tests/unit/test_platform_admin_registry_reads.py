"""An org-wide rollup reads the repository registry once per org, not once per namespace.

A platform admin's check at writer or above on a namespace no claim or grant covers is
covered unless the namespace is a repository, read from the registry at the check
(`authz._platform_covers`). A rollup that asks that check over many namespaces
(`learnings.quality` with no namespace, `skills.reach`) reads the org's repositories in
one statement (`directory.repositories_read_once`). These tests count the registry
statements, compare every caller's answers with the checks made one namespace at a
time, and run the point read and the org read on clickhouse-local.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.context import OrgScopeFilter
from server.auth.jwt import AuthInfo
from server.code.domain.index import repos
from server.code.store.index import CodeRepo
from server.core import grant_cache
from server.core.errors import BackendUnavailableError
from server.identity.app import namespace_classification as classification
from server.memory.api.models_learnings import LearningsQualityInput
from server.operations.base import Role, grant_rank
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

ORG = "acme"
CONFIGURED = "code-configured"  # an operator's entry: a repository with no registry read
# The org's registry, one merged row per namespace: a repository added from the page, a
# maintainer's access row and a removed repository, which are none.
REGISTRY = {
    "repo-page": {"active": True, "row_kind": "page"},
    "repo-access": {"active": True, "row_kind": "access"},
    "repo-removed": {"active": False, "row_kind": "page"},
}
NAMES = ["team-a", "repo-page", "team-b", "repo-access", "repo-removed", CONFIGURED]

pytestmark = pytest.mark.registry_rows


REGISTRY_READS = "loom.code_repos"


@dataclass
class _Outage:
    """While `down`, both registry reads raise."""

    down: bool = False


@pytest.fixture
def outage() -> _Outage:
    return _Outage()


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, outage: _Outage) -> RecordingCH:
    """A client answering the point read and the org read from `REGISTRY`, and any
    other statement with no rows."""
    entry = repo_config(org=ORG, namespace=CONFIGURED, repo="acme/configured")
    monkeypatch.setattr(
        repos, "config_entry", lambda org, ns: entry if (org, ns) == (ORG, CONFIGURED) else None
    )
    monkeypatch.setattr(repos, "configured_repos", lambda: [entry])
    monkeypatch.setattr(classification, "restricted_set", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(settings, "code_self_service_enabled", True)

    def point_read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if outage.down:
            raise OSError("registry down")
        row = REGISTRY.get(params["ns"]) if params["org"] == ORG else None
        return [row] if row else []

    def org_read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if outage.down:
            raise OSError("registry down")
        if params["org"] != ORG:
            return []
        return [
            {"namespace": ns}
            for ns, row in REGISTRY.items()
            if row["active"] and row["row_kind"] != "access"
        ]

    ch = RecordingCH(strict=False)
    ch.on("SELECT active, row_kind FROM loom.code_repos", point_read)
    ch.on("SELECT namespace FROM loom.code_repos", org_read)
    return ch.install(monkeypatch)


def _platform_admin() -> AuthInfo:
    # A dashboard session's claim names only the person's own namespace.
    return principal(Role.PLATFORM_ADMIN, org=ORG, namespaces=("personal",), service_account=False)


# Not a repository to platform authority: no row, an access row, a removed row.
PLATFORM_ADMIN_SEES = ["team-a", "team-b", "repo-access", "repo-removed"]


async def test_a_platform_admins_quality_rollup_reads_the_registry_once(
    registry: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import context
    from server.memory.app.learnings import handle_learnings_quality
    from server.memory.store import learnings as learnings_repo

    kept: list[list[str] | None] = []

    async def quality(where: str, params: dict[str, Any], private: list[str] | None) -> list:
        kept.append(private)
        return []

    monkeypatch.setattr(
        context, "resolve_org_scope", AsyncMock(return_value=OrgScopeFilter(True, "", {}))
    )
    monkeypatch.setattr(
        learnings_repo, "private_candidate_namespaces", AsyncMock(return_value=NAMES)
    )
    monkeypatch.setattr(learnings_repo, "quality_by_namespace", quality)
    with acting_as(_platform_admin()):
        await handle_learnings_quality(LearningsQualityInput(org=ORG, source_kind=None))
    assert kept == [PLATFORM_ADMIN_SEES]
    assert len(registry.statements(REGISTRY_READS)) == 1


async def test_a_platform_admins_skill_list_reads_the_registry_once(
    registry: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.fanout import Split
    from server.identity.api.models_skills import SkillListInput
    from server.identity.app import skills

    monkeypatch.setattr(skills, "namespaces_to_search", AsyncMock(return_value=Split(NAMES, [])))
    with acting_as(_platform_admin()):
        await skills.handle_skill_list(SkillListInput(org=ORG, namespace="team-a", kind="team"))
    assert _reads(registry) == ["org"]


async def test_a_platform_admins_skill_reach_reads_the_registry_once(registry: RecordingCH) -> None:
    from server.identity.app import skills

    with acting_as(_platform_admin()):
        readable, writable, administered = await skills.reach(ORG, NAMES, admin=True)
    assert readable == NAMES  # platform authority reads every repository
    assert writable == administered == set(PLATFORM_ADMIN_SEES)
    assert len(registry.statements(REGISTRY_READS)) == 1


@pytest.mark.claim_cap
async def test_a_platform_admins_approvals_bell_reads_the_registry_and_grants_once(
    registry: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bell asks the gate at admin about each namespace with no admin that a window
    holds: one registry read for all of them and, with the gate refusing two of them (a
    repository from the page and an operator's), one read of the caller's grants (the
    cached grant map), not one per refused namespace. It keeps the requests the checks
    one namespace at a time keep."""
    from datetime import datetime

    from server.auth import aliases, service_accounts
    from server.identity.api.models_grants import GrantsPendingForMeInput
    from server.identity.app.grants import handle_grants_pending_for_me
    from server.identity.domain.grants import PendingGrant
    from server.identity.store import grants as grants_repo

    at = datetime(2026, 9, 18, 12)
    requests = [
        PendingGrant.from_row(
            {
                "namespace": ns,
                "kind": "memory",
                "subject": "bob",
                "role": "writer",
                "status": "pending",
                "pending_role": None,
                "pending_since": at,
                "granted_at": at,
                "has_admin": False,
            }
        )
        for ns in NAMES
    ]
    monkeypatch.setattr(grants_repo, "pending_to_decide", AsyncMock(return_value=(requests, None)))
    monkeypatch.setattr(aliases, "subject_aliases", AsyncMock(return_value=["ops"]))
    monkeypatch.setattr(service_accounts, "inheriting_creator", AsyncMock(return_value=None))
    with acting_as(_platform_admin()):
        out = await handle_grants_pending_for_me(GrantsPendingForMeInput(org=ORG))
    assert [r.namespace for r in out.rows] == PLATFORM_ADMIN_SEES
    assert _reads(registry) == ["org"]
    assert len(registry.statements("loom.namespace_grants")) == 1


def _member() -> AuthInfo:
    return principal(Role.WRITER, org=ORG, namespaces=("*",), service_account=False)


def _scoped() -> AuthInfo:
    return principal(
        Role.ADMIN,
        org=ORG,
        namespaces=("team-a", "repo-page"),
        ns_roles=(("team-a", "admin"), ("repo-page", "viewer")),
        service_account=False,
    )


def _org_admin() -> AuthInfo:
    return principal(Role.ORG_ADMIN, org=ORG, namespaces=("*",), service_account=False)


ADMIN_GRANTS = {"team-b": grant_rank("admin"), "repo-page": grant_rank("admin")}


@pytest.mark.parametrize(
    ("caller", "grants", "sees", "reads"),
    [
        (_platform_admin, {}, PLATFORM_ADMIN_SEES, 1),
        # A grant admits a platform admin before the registry is asked.
        (
            _platform_admin,
            ADMIN_GRANTS,
            ["team-a", "repo-page", "team-b", "repo-access", "repo-removed"],
            1,
        ),
        # A member's admin grants decide, a repository's included; the scoped token's
        # own roles; an org admin's `*` claim covers every namespace. None reads the
        # registry: platform authority is never asked for them.
        (_member, ADMIN_GRANTS, ["repo-page", "team-b"], 0),
        (_scoped, {}, ["team-a"], 0),
        (_org_admin, {}, NAMES, 0),
    ],
)
async def test_each_caller_sees_what_its_checks_one_by_one_see(
    registry: RecordingCH,
    monkeypatch: pytest.MonkeyPatch,
    caller: Any,
    grants: dict[str, int],
    sees: list[str],
    reads: int,
) -> None:
    from server.memory.app.learning_access import (
        private_candidates_visible,
        private_candidates_visible_in,
    )

    held = grant_cache.GrantMap(grants)
    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=held))
    with acting_as(caller()):
        one_by_one = [ns for ns in NAMES if await private_candidates_visible(ORG, ns)]
        point_reads = len(registry.statements(REGISTRY_READS))
        assert await private_candidates_visible_in(ORG, NAMES) == one_by_one == sees
    assert len(registry.statements(REGISTRY_READS)) - point_reads == reads


async def test_an_unreadable_registry_answers_the_rollup_a_retry(
    registry: RecordingCH, outage: _Outage
) -> None:
    """As a check one namespace at a time does: a 503, never the namespaces passed over."""
    from server.memory.app.learning_access import private_candidates_visible_in

    outage.down = True
    with acting_as(_platform_admin()), pytest.raises(BackendUnavailableError):
        await private_candidates_visible_in(ORG, NAMES)


async def test_no_check_outside_the_rollup_answers_from_its_read(registry: RecordingCH) -> None:
    """The org's set ends with the call: a check after it reads its row at the check, and
    the next rollup reads the org again."""
    from server.auth.directory import repositories_read
    from server.memory.app.learning_access import (
        private_candidates_visible,
        private_candidates_visible_in,
    )

    with acting_as(_platform_admin()):
        await private_candidates_visible_in(ORG, NAMES)
        assert repositories_read() is None
        assert await private_candidates_visible(ORG, "team-a")
        await private_candidates_visible_in(ORG, NAMES)
    assert _reads(registry) == ["org", "point", "org"]


def _reads(registry: RecordingCH) -> list[str]:
    """Each registry statement sent, in order: a point read or the org read."""
    return [
        "point" if "namespace = {ns:String}" in s.sql else "org"
        for s in registry.statements(REGISTRY_READS)
    ]


@pytest.mark.parametrize(
    ("call", "reads"),
    [
        # One namespace: each check's key read, as on `main`.
        ("skill.get", ["point"]),
        ("skill.usage", ["point"]),
        ("skill.usage by_subject", ["point", "point"]),  # a writer and an admin check
    ],
)
async def test_a_skill_read_of_one_namespace_keeps_its_point_reads(
    registry: RecordingCH, call: str, reads: list[str]
) -> None:
    from server.identity.api.models_skills import SkillGetInput, SkillUsageInput
    from server.identity.app.skill_usage import handle_skill_usage
    from server.identity.app.skills import handle_skill_get

    with acting_as(_platform_admin()):
        if call == "skill.get":
            await handle_skill_get(SkillGetInput(org=ORG, namespace="team-a", name="deploy"))
        else:
            by_subject = call == "skill.usage by_subject"
            await handle_skill_usage(
                SkillUsageInput(org=ORG, namespace="team-a", by_subject=by_subject)
            )
    assert _reads(registry) == reads


async def test_the_org_read_reads_no_registry_with_self_service_off(
    registry: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the point read: with self-service off the snapshot reads no registry either."""
    from server.code.app.index import repo_registry

    assert await repo_registry.registered_namespaces(ORG) == {"repo-page"}
    assert len(registry.statements(REGISTRY_READS)) == 1
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    assert await repo_registry.registered_namespaces(ORG) == frozenset()
    assert len(registry.statements(REGISTRY_READS)) == 1


needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

_COLUMNS = "org, namespace, repo, git_remote, git_branch, row_kind, active, version"


def _row(org: str, ns: str, kind: str, active: bool, version: int) -> str:
    return (
        f"INSERT INTO loom.code_repos ({_COLUMNS}) VALUES "
        f"('{org}', '{ns}', 'acme/r', 'https://example.com/acme/r', 'main', '{kind}', "
        f"{str(active).lower()}, {version})"
    )


@needs_clickhouse
async def test_the_org_read_agrees_with_the_point_read_on_clickhouse() -> None:
    """Merges are stopped, so each insert stays its own part and only `FINAL` decides
    which version counts."""
    ch = LocalCH(
        ddl("code_repos"),
        "SYSTEM STOP MERGES loom.code_repos",
        _row(ORG, "repo-page", "page", True, 1),
        _row(ORG, "repo-unkinded", "", True, 1),
        _row(ORG, "repo-access", "access", True, 1),
        _row(ORG, "repo-removed", "page", True, 1),
        _row(ORG, "repo-removed", "page", False, 2),
        _row(ORG, "repo-readded", "page", False, 1),
        _row(ORG, "repo-readded", "page", True, 2),
        _row("other", "repo-elsewhere", "page", True, 1),
    )
    store = CodeRepo(ch)
    found = await store.registered_repository_namespaces(ORG)
    assert found == {"repo-page", "repo-unkinded", "repo-readded"}
    for ns in ("repo-page", "repo-unkinded", "repo-access", "repo-removed", "repo-readded"):
        assert await store.is_registered_repository(ORG, ns) is (ns in found)
    for ns in ("team", "repo-elsewhere"):
        assert await store.is_registered_repository(ORG, ns) is False and ns not in found


async def test_the_read_is_kept_per_org(registry: RecordingCH) -> None:
    """Inside one scope, a check in another org reads that org, not the first one's set."""
    from server.auth.directory import directory, repositories_read_once

    with repositories_read_once(["repo-page", "team-a"]):
        assert await directory().is_repository(ORG, "repo-page")
        assert not await directory().is_repository("other", "repo-page")
        assert not await directory().is_repository(ORG, "team-a")
    assert _reads(registry) == ["org", "org"]
    assert [s.params["org"] for s in registry.statements(REGISTRY_READS)] == [ORG, "other"]


async def test_an_org_wide_read_and_its_checks_share_one_read(registry: RecordingCH) -> None:
    """With no namespaces named, as `erasure.status` and `erasure.list` open it, the org's
    repository list and every check after it answer from one read."""
    from server.auth.directory import directory, repositories_read_once

    with repositories_read_once():
        assert "repo-page" in await directory().repositories(ORG)
        found = [ns for ns in NAMES if await directory().is_repository(ORG, ns)]
        assert "repo-page" in await directory().repositories(ORG)
    assert found == ["repo-page", CONFIGURED]
    assert _reads(registry) == ["org"]
