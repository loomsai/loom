"""A listing over the configured repositories derives them once.

Deriving the configured entries parses the operator's configuration and takes a
`realpath` and a `stat` of every entry's clone directory. A call that walks every entry
and asks, for each, a helper that takes one namespace (the gate, its classification, its
trunk) derives them again per entry: the entries squared, on the event loop, and no
other request is answered until it ends. A read that asks each of a namespace's memories
for the trunk its tag names derives them per memory.

The entries here go through the real configuration parse and the real gate: two orgs,
repositories of several branches whose trunk is neither first nor last, a branch added
from the Repositories page, and entries the caller may only ask to join or may not see.
Each listing's answer is asserted beside its derivation count.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_repos import CodeReposInput
from server.code.app import index_status, repo_scope
from server.code.app import repos as listing
from server.code.app.index import repo_registry
from server.code.domain.anchor import Definition
from server.code.domain.index import repos
from server.code.domain.index.remote import repo_tag
from server.core.hashing import served_content_sha256
from server.identity.app import namespace_classification
from server.memory.app import code_link_reads, code_renames, code_unlinked
from server.memory.store.code_links import LinkRow, link_row
from server.operations.base import Role
from server.settings import settings
from server.tracker.domain import namespaces as tracker_namespaces
from server.transport import namespace_resolve
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

ME = "avery@example.com"


def _entry(org: str, namespace: str, repo: str, branch: str, **fields: Any) -> dict[str, Any]:
    return {"org": org, "namespace": namespace, "repo": repo, "git_branch": branch, **fields}


# org `o`, the caller's. `p` configures one release branch of a repository whose trunk
# only `o` does: that branch is the repository's trunk in `p`.
ENTRIES = [
    _entry("o", "code-widgets-26-1", "acme/widgets", "26.1", org_readable=True),
    _entry("o", "code-widgets", "acme/widgets", "main", org_readable=True),
    _entry("o", "code-widgets-26-2", "acme/widgets", "26.2", org_readable=True),
    _entry("o", "code-gears-25-8", "acme/gears", "25.8"),  # the caller holds a grant
    _entry("o", "code-gears", "acme/gears", "main"),  # no grant: may ask to join
    _entry("o", "code-safe", "acme/safe", "main", classification="restricted"),
    _entry("o", "code-vault", "acme/vault", "main", classification="restricted"),  # closed
    _entry("p", "code-p-widgets", "acme/widgets", "26.1", org_readable=True),
]
# a branch a member added from the Repositories page
PAGE_BRANCH = ("o", "code-widgets-25-3")


def _directory() -> RecordingCH:
    """The directory rows the listing and the gate read: `code-vault` is closed, the
    entries the caller may ask to join have a rule, the caller reads `code-gears-25-8` by
    grant, and nobody maintains `code-gears`."""
    ch = RecordingCH(strict=False)
    ch.on(
        "toString(join_policy) AS join_policy",
        [
            {
                "org": "o",
                "namespace": "code-vault",
                "kind": "code",
                "join_policy": "closed",
                "classification": "standard",
            },
            {
                "org": "o",
                "namespace": "code-widgets",
                "kind": "code",
                "join_policy": "open",
                "classification": "standard",
            },
            *(
                {
                    "org": "o",
                    "namespace": ns,
                    "kind": "code",
                    "join_policy": "approval",
                    "classification": "standard",
                }
                for ns in ("code-gears", "code-safe", "code-widgets-25-3")
            ),
        ],
    )
    ch.on(
        "WHERE (org, lower(subject)) IN",
        [{"org": "o", "namespace": "code-gears-25-8", "status": "active", "role": "viewer"}],
    )
    ch.on(
        "WHERE role = 'admin'",
        [{"org": "o", "namespace": ns} for ns in ("code-widgets", "code-safe", "code-vault")],
    )
    return ch


def _page_row(namespace: str, branch: str) -> Any:
    """The registry row of a branch of `acme/widgets` a member of `o` added from the page."""
    return repo_config(
        org="o",
        namespace=namespace,
        repo="acme/widgets",
        git_remote="https://github.com/acme/widgets.git",
        git_branch=branch,
        source="registry",
        row_kind="page",
    )


@pytest.fixture
def derivations(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """The entries above as the configured ones, the directory they are gated by, and
    the number of times the operator's entries are derived."""

    async def status(cfg: Any, **_: Any) -> Any:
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
            embedding_coverage=1.0,
        )

    async def registry_as_set(**_: Any) -> list[Any]:
        return []

    count = [0]
    derive = repos._configured_from_env

    def counted(config: Any, errors: dict[str, str]) -> list[Any]:
        count[0] += 1
        return derive(config, errors)

    monkeypatch.setattr(settings, "code_repos_json", json.dumps(ENTRIES))
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", registry_as_set)
    monkeypatch.setattr(index_status, "_repo_status", status)
    monkeypatch.setattr(repos, "_configured_from_env", counted)
    _directory().install(monkeypatch)
    repos.set_registry_repos([_page_row(PAGE_BRANCH[1], "25.3")], frozenset({PAGE_BRANCH}))
    index_status.reset_repo_status_cache()
    namespace_classification.reset()
    yield count
    repos.reset_for_tests()
    index_status.reset_repo_status_cache()
    namespace_classification.reset()


def _member() -> Any:
    """A person of org `o` whose token names only a memory namespace of their own."""
    return principal(
        Role.VIEWER, org="o", namespaces=("personal",), subject=ME, service_account=False
    )


# namespace, readable, primary namespace, classification, join policy, role, why refused
LISTED = [
    ("code-widgets-26-1", True, "code-widgets", "standard", "approval", "", ""),
    ("code-widgets", True, "code-widgets", "standard", "open", "", ""),
    ("code-widgets-26-2", True, "code-widgets", "standard", "approval", "", ""),
    ("code-gears-25-8", True, "code-gears", "standard", "approval", "viewer", ""),
    ("code-gears", False, "", "standard", "approval", "", "not_member"),
    ("code-safe", False, "", "restricted", "approval", "", "not_member"),
    ("code-widgets-25-3", False, "", "standard", "approval", "", "not_member"),
]


async def test_code_repos_lists_what_the_caller_may_read_or_ask_to_join(
    derivations: list[int],
) -> None:
    """The closed restricted entry and the other org's entry are not listed; an entry
    the caller may not read carries no status."""
    with acting_as(_member()):
        out = await listing.handle_code_repos(CodeReposInput(org="o"))
    assert [
        (
            r.namespace,
            r.readable,
            r.primary_namespace,
            r.classification,
            r.join_policy,
            r.my_role,
            r.unreadable_reason,
        )
        for r in out.repos
    ] == LISTED
    assert {r.org for r in out.repos} == {"o"}
    assert [r.git_head for r in out.repos] == ["h", "h", "h", "h", "", "", ""]
    assert [r.has_maintainer for r in out.repos] == [False, True, False, False, False, True, False]
    assert [r.source for r in out.repos] == ["config"] * 6 + ["registry"]


async def test_code_repos_derives_the_configured_entries_once(derivations: list[int]) -> None:
    """The listing asks the gate about every entry, and the gate asks for the entry's
    classification and whether it is a repository: outside a block each answer derives
    every entry."""
    with acting_as(_member()):
        await listing.handle_code_repos(CodeReposInput(org="o"))
    assert derivations == [1], f"one listing derived the operator's entries {derivations[0]} times"


def _tag(repo: str) -> str:
    return repo_tag(f"https://github.com/{repo}.git")


async def _stale_links_asked(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What `stale_links` asks the link store for on a memory namespace."""
    asked: dict[str, Any] = {}

    async def stale_of_served(org: str, namespace: str, states: list[str], **kw: Any) -> list[Any]:
        asked.update(kw)
        return []

    monkeypatch.setattr(code_link_reads.store, "stale_of_served", stale_of_served)
    with acting_as(_member()):
        await code_link_reads.stale_links("o", "personal", None, limit=5)
    return asked


async def test_the_stale_links_of_a_memory_namespace_are_read_in_each_readable_trunk(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory namespace's links are in the trunk its `repo:` tag names: every entry
    of the org under its repository's trunk, read among those the caller may read."""
    asked = await _stale_links_asked(monkeypatch)
    widgets, gears = (_tag("acme/widgets"), "code-widgets"), (_tag("acme/gears"), "code-gears")
    assert asked["trunk"] == ""
    assert asked["tag_namespaces"] == [
        *[widgets] * 3,
        *[gears] * 2,
        (_tag("acme/safe"), "code-safe"),
        (_tag("acme/vault"), "code-vault"),
        widgets,  # the branch added from the page
    ]
    # org-readable; the caller's grant is on a branch of `acme/gears`, not its trunk
    assert asked["readable"] == ["code-widgets"]


async def test_stale_links_derive_the_configured_entries_once(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each entry of the org is asked for its trunk, and the gate for each trunk."""
    await _stale_links_asked(monkeypatch)
    assert derivations == [1], f"one read derived the operator's entries {derivations[0]} times"


async def test_repo_names_are_each_repository_under_its_trunk(derivations: list[int]) -> None:
    assert repo_scope.repo_names("o") == {
        _tag("acme/widgets"): ("acme/widgets", "code-widgets"),
        _tag("acme/gears"): ("acme/gears", "code-gears"),
        _tag("acme/safe"): ("acme/safe", "code-safe"),
        _tag("acme/vault"): ("acme/vault", "code-vault"),
    }
    # a repository's trunk is chosen within an org
    assert repo_scope.repo_names("p") == {_tag("acme/widgets"): ("acme/widgets", "code-p-widgets")}


async def test_repo_names_derive_the_configured_entries_once(derivations: list[int]) -> None:
    """Each entry of the org is asked for its trunk."""
    repo_scope.repo_names("o")
    assert derivations == [1], f"one listing derived the operator's entries {derivations[0]} times"


def _memory(key: str, text: str, *repositories: str) -> dict[str, Any]:
    """A served memory of the caller's memory namespace, tagged with `repositories`."""
    return {
        "namespace": "personal",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "mid": f"id-{key}",
        "value": text,
        "tags": [_tag(r) for r in repositories],
        "files": [],
        "sha": f"sha-{key}",
        "version": 1_000_000,  # ns: before the queue time the link pass has read to
    }


async def _unlinked(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, list[str]], list[str]]:
    """Each cause's memory keys for five memories that name code and hold no link, and
    the memories whose links were read."""
    memories = [
        _memory("widgets-1", "`Reader.read_rows` retries twice.", "acme/widgets"),
        _memory("gears", "`Reader.read_rows` retries twice.", "acme/gears"),
        _memory("untagged", "`Reader.read_rows` retries twice."),
        _memory("vault", "`Reader.read_rows` retries twice.", "acme/vault"),
        _memory("widgets-2", "`Planner.plan_all` batches.", "acme/widgets"),
    ]
    cursors = {"queue": '[5000, 7, "o", "personal", "a", "-", "-", "k"]', "backfill": '{"done": 1}'}
    asked: list[str] = []

    async def served(org: str, namespace: str, keys: Any = None, *, limit: int) -> list[Any]:
        return memories

    async def link_states(org: str, namespace: str, ids: list[str]) -> list[Any]:
        asked.extend(ids)
        return []

    async def cursor(name: str, *, namespace: str) -> str:
        return cursors[name]

    monkeypatch.setattr(code_unlinked.store, "linkable_of_namespace", served)
    monkeypatch.setattr(code_unlinked.store, "link_states", link_states)
    monkeypatch.setattr(code_unlinked.code, "link_cursor", cursor)
    with acting_as(_member()):
        out = await code_unlinked.unlinked("o", "personal")
    return {c: [m["memory_key"] for m in rows] for c, rows in out.items() if rows}, asked


async def test_an_unlinked_memory_is_counted_under_the_repository_its_tag_names(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory tagged with a repository whose trunk the caller may not read counts as
    naming none, and its links are not read."""
    causes, asked = await _unlinked(monkeypatch)
    assert causes == {
        "no_repository": ["gears", "untagged", "vault"],
        "name_unresolved": ["widgets-1", "widgets-2"],
    }
    assert asked == ["id-widgets-1", "id-widgets-2"]


async def test_the_unlinked_read_derives_the_configured_entries_once_for_its_memories(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the org indexes a repository is one derivation; then each memory is
    asked for the trunk its tag names, and the gate for each trunk."""
    await _unlinked(monkeypatch)
    assert derivations == [2], f"one read derived the operator's entries {derivations[0]} times"


# The fingerprint rules a link was checked under, and a definition renamed in its file.
RULES = "rules-1"
PATH = "src/io/reader.py"
WAS, NOW = "src.io.reader::Reader::read_rows", "src.io.reader::Reader::fetch_rows"


def _head(key: str, text: str, repository: str) -> dict[str, Any]:
    """`_memory` as the rename plan reads a head: its text as stored, and its status."""
    return _memory(key, text, repository) | {"value": json.dumps(text), "status": "active"}


def _moved(head: dict[str, Any]) -> LinkRow:
    """The link made from `head` in `code-widgets`, to a definition renamed since."""
    return link_row(
        memory_id=head["mid"],
        code_namespace="code-widgets",
        inputs_hash=code_link_reads.memory_inputs(head, "code-widgets"),
        path=PATH,
        qualified_name=NOW,
        state="moved",
        anchored_path=PATH,
        anchored_name=WAS,
        body_hash="h1",
        checked_hash="h1",
        fingerprint_version=RULES,
    )


async def _planned(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The rename plans of three memories of the caller's memory namespace, each with a
    `moved` link in a repository's trunk."""
    heads = [
        _head("m1", "`read_rows` retries twice.", "acme/widgets"),
        _head("m2", "read_rows retries twice.", "acme/widgets"),
        # its link was made when it was tagged with `acme/widgets`: not one of it now
        _head("m3", "`read_rows` retries twice.", "acme/gears"),
    ]
    links = [_moved(h) for h in heads]

    async def stale_of_served(org: str, namespace: str, states: list[str], **kw: Any) -> list[Any]:
        assert states == ["moved"] and kw["readable"] == ["code-widgets"]
        return [{"memory_id": a["memory_id"], "code_namespace": "code-widgets"} for a in links]

    async def memory_heads(org: str, ids: list[str]) -> list[Any]:
        return heads

    async def for_memories(org: str, ids: list[str]) -> list[Any]:
        return links

    async def candidates(org: str, cns: str, *, names: list[str]) -> list[Any]:
        return [Definition(path=PATH, qualified_name=NOW, name="fetch_rows")]

    async def live_paths(org: str, cns: str, refs: list[str]) -> dict[str, str]:
        return {r: r for r in refs}

    monkeypatch.setattr(code_renames, "fingerprint_version", lambda: RULES)
    monkeypatch.setattr(code_renames.store, "stale_of_served", stale_of_served)
    monkeypatch.setattr(code_renames.store, "memory_heads", memory_heads)
    monkeypatch.setattr(code_renames.store, "for_memories", for_memories)
    monkeypatch.setattr(code_renames.code, "candidates", candidates)
    monkeypatch.setattr(code_renames.code, "live_paths", live_paths)
    with acting_as(_member()):
        return await code_renames.planned("o", "personal")


async def test_a_rename_is_planned_for_a_memory_whose_link_is_of_it_as_it_is_now(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "`read_rows` retries twice."
    assert await _planned(monkeypatch) == [
        {
            "memory_key": "m1",
            "memory_id": "id-m1",
            "edits": [{"start": 1, "end": 10, "old": "read_rows", "new": "fetch_rows"}],
            "content_sha256": served_content_sha256(text),
        },
        {"memory_key": "m2", "memory_id": "id-m2", "reason": "prose_occurrence"},
    ]


async def test_the_rename_plan_derives_the_configured_entries_once_for_its_memories(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The moved links are listed in one derivation (`stale_links`); then each memory
    is asked for the trunk its tag names."""
    await _planned(monkeypatch)
    assert derivations == [2], f"one plan derived the operator's entries {derivations[0]} times"


def _suggestable(monkeypatch: pytest.MonkeyPatch, *named: str) -> list[str]:
    """The namespaces a refusal may name to a person of org `o` whose token names
    `named`; one tracker namespace is configured, whose classification is asked too."""
    tracker = tracker_namespaces.TrackerNamespace(org="o", namespace="tracker-widgets")
    monkeypatch.setattr(
        tracker_namespaces,
        "org_namespaces",
        lambda org: {tracker.namespace: tracker} if org == "o" else {},
    )
    caller = principal(Role.VIEWER, org="o", namespaces=named, subject=ME, service_account=False)
    return namespace_resolve.suggestable("o", caller.can_access)


async def test_a_refusal_names_a_restricted_namespace_only_to_a_token_that_names_it(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restricted by its configuration (`code-safe`, `code-vault`) or by its directory
    row (`code-gears`); another org's entry is never named."""
    await namespace_classification.restricted_set("o")
    namespace_classification.note_restricted("o", "code-gears")
    standard = ["code-widgets-26-1", "code-widgets", "code-widgets-26-2", "code-gears-25-8"]
    assert _suggestable(monkeypatch, "personal") == [
        *standard,
        "code-widgets-25-3",
        "tracker-widgets",
    ]
    assert _suggestable(monkeypatch, "personal", "code-gears", "code-safe") == [
        *standard,
        "code-gears",
        "code-safe",
        "code-widgets-25-3",
        "tracker-widgets",
    ]


async def test_the_namespaces_a_refusal_may_name_derive_the_configured_entries_once(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each entry of the org that its configuration does not restrict, and each tracker
    namespace, is asked whether its directory row does."""
    _suggestable(monkeypatch, "personal")
    assert derivations == [1], f"one listing derived the operator's entries {derivations[0]} times"


def _namespaces(org: str = "o") -> list[str]:
    return [c.namespace for c in repos.configured_repos() if c.org == org]


async def test_a_block_reads_a_registry_snapshot_that_replaces_the_one_it_read(
    derivations: list[int],
) -> None:
    """The next answer is the new snapshot's, with nothing derived again: a branch it
    adds from the page is listed, the page branch it no longer holds is not, and a
    maintainer's access row restricts an operator entry."""
    access = repo_config(
        org="o", namespace="code-gears", classification="restricted", row_kind="access"
    )
    added = ("o", "code-widgets-24-8")
    with repos.derived_once():
        assert "code-widgets-25-3" in _namespaces()
        assert "code-widgets-24-8" not in _namespaces()
        assert namespace_classification.config_classification("o", "code-gears") == "standard"
        repos.set_registry_repos(
            [access, _page_row(added[1], "24.8")], frozenset({PAGE_BRANCH, added})
        )
        assert "code-widgets-24-8" in _namespaces()
        assert "code-widgets-25-3" not in _namespaces()
        assert namespace_classification.config_classification("o", "code-gears") == "restricted"
    assert derivations == [1]


async def test_what_a_block_held_is_not_read_once_it_ends(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's configuration is read once per block: a change to it is in the
    first answer after the block, and in a task the block started that outlives it."""
    release = asyncio.Event()

    async def later() -> list[str]:
        await release.wait()
        return _namespaces("p")

    with repos.derived_once():
        task = asyncio.create_task(later())
        assert _namespaces("p") == ["code-p-widgets"]
        with repos.derived_once():  # a block inside a block is the outer one
            assert _namespaces("p") == ["code-p-widgets"]
        monkeypatch.setattr(settings, "code_repos_json", json.dumps(ENTRIES[:-1]))
        assert _namespaces("p") == ["code-p-widgets"]
    assert derivations == [1]
    release.set()
    assert await task == []
    assert _namespaces("p") == []
    assert derivations == [3]


async def test_a_block_hands_out_copies_of_the_lists_it_holds(derivations: list[int]) -> None:
    """A caller that changes a list it was handed changes no later answer."""
    with repos.derived_once():
        for _ in range(2):  # the call that derives the entries, then one that reads them held
            repos._operator_entries().clear()
        repos.configured_repos().clear()
        assert repos.operator_orgs() == {"o", "p"}
        assert "code-widgets" in _namespaces()
    assert derivations == [1]
