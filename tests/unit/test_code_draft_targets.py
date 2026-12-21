"""code.draft_targets' handler with the index counts, the role and the drafts in memory:
which scopes a file offers and their counts, a maintainer's waiting draft, a reader's
unknown states, a drafts read that fails, a role read that cannot be verified, a file the
trunk's index does not hold and a repository the caller cannot read."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_draft_doc import CodeDraftTargetsInput
from server.code.api.ops_draft_doc import OPERATIONS
from server.code.app import draft_targets as handler
from server.code.app import repo_scope
from server.core.errors import NotFoundError, OverloadedError, ValidationError
from server.knowledge.app import code_drafts
from server.knowledge.app.code_drafts import CodeDraftState
from server.observability.event_args import bounded_error
from server.operations.base import Role

RID = "a1b2c3d4e5"
TRUNK = "code-shop"
DRAFT_ID = "7f3a9c1e-0000-4000-8000-000000000001"
FILE = "src/pkg/storage/s3.py"


@dataclass
class World:
    # Per scope prefix: (live files, files of a code language).
    counts: dict[str, tuple[int, int]] = field(
        default_factory=lambda: {"src/pkg/storage/": (2, 2), "src/pkg/": (6, 5)}
    )
    indexed: set[str] = field(default_factory=lambda: {FILE})
    reach: bool | None = True
    waiting: set[str] = field(default_factory=set)
    drafts_fail: bool = False
    asked: list[dict[str, Any]] = field(default_factory=list)
    states_read: list[list[str]] = field(default_factory=list)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def readable(org: str, *, repo: str, namespace: str, files_row: bool = False) -> Any:
        if repo not in ("acme/shop", TRUNK):
            return None
        repository = repo_scope.Repository(RID, "acme/shop", TRUNK)
        return repo_scope.ReadableRepository(repository, TRUNK, SimpleNamespace())

    class Repo:
        async def draft_target_counts(
            self, org: str, ns: str, *, file: str, prefixes: list[str], non_code: list[str]
        ) -> tuple[bool, list[int], list[int]]:
            w.asked.append({"ns": ns, "file": file, "prefixes": prefixes, "non_code": non_code})
            if file not in w.indexed:
                return False, [], []
            return (
                True,
                [w.counts.get(p, (0, 0))[0] for p in prefixes],
                [w.counts.get(p, (0, 0))[1] for p in prefixes],
            )

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        assert (ns, role) == (TRUNK, Role.WRITER)
        return w.reach

    async def states(org: str, ns: str, uris: list[str], *, requester: str) -> Any:
        w.states_read.append(list(uris))
        if w.drafts_fail:
            raise RuntimeError("ClickHouse timed out")
        row = SimpleNamespace(draft_id=DRAFT_ID)
        return {
            uri: CodeDraftState(
                source_uri=uri,
                open_digests=frozenset(),
                own_open=None,
                waiting=row if uri in w.waiting else None,  # type: ignore[arg-type]
                live_revision=0,
                live_meta=None,
                live_is_drafted=False,
                rejected=None,
            )
            for uri in uris
        }

    monkeypatch.setattr(handler, "require_code_intel", lambda: None)
    monkeypatch.setattr(repo_scope, "readable_repository", readable)
    monkeypatch.setattr(handler, "CodeRepo", Repo)
    monkeypatch.setattr(handler.authz, "row_reach", row_reach)
    monkeypatch.setattr(code_drafts, "code_draft_states", states)
    monkeypatch.setattr(handler.document_rules, "review_actor", lambda: "human:dana")
    monkeypatch.setattr(handler.drafts_app, "dashboard_origin", lambda: "https://loom.example")
    return w


async def _call(path: str = FILE, repo: str = "acme/shop") -> Any:
    return await handler.handle_code_draft_targets(
        CodeDraftTargetsInput(org="acme", repo=repo, path=path)
    )


def _rows(answer: Any) -> list[tuple[str, str, int, str, str]]:
    return [(t.path, t.kind, t.files, t.source_uri, t.state) for t in answer.targets]


def test_the_op_is_a_read_whose_handler_authorizes() -> None:
    (op,) = [o for o in OPERATIONS if o.name == "code.draft_targets"]
    assert op.read_only and op.required_role == Role.VIEWER
    assert op.skip_namespace_authz and op.row_scoped and op.maturity == "experimental"


async def test_maintainer_gets_both_targets_with_counts(world: World) -> None:
    answer = await _call()
    assert (answer.repo, answer.namespace, answer.may_draft, answer.degraded) == (
        "acme/shop",
        TRUNK,
        True,
        [],
    )
    assert _rows(answer) == [
        ("src/pkg/storage", "directory", 2, "code-doc:src/pkg/storage", "none"),
        ("src/pkg", "module", 6, "code-doc:src/pkg", "none"),
    ]
    assert [t.command for t in answer.targets] == [
        "loom docs from-code src/pkg/storage --repo acme/shop",
        "loom docs from-code src/pkg --repo acme/shop",
    ]
    assert world.asked == [
        {
            "ns": TRUNK,
            "file": FILE,
            "prefixes": ["src/pkg/storage/", "src/pkg/"],
            "non_code": ["", "config", "css", "doc"],
        }
    ]
    assert world.states_read == [["code-doc:src/pkg/storage", "code-doc:src/pkg"]]


async def test_maintainer_gets_waiting(world: World) -> None:
    world.waiting = {"code-doc:src/pkg"}
    directory, module = (await _call()).targets
    assert (directory.state, directory.draft_id, directory.review_url) == ("none", "", "")
    assert (module.state, module.draft_id) == ("waiting", DRAFT_ID)
    assert module.review_url == (
        "https://loom.example/library?namespace=code-shop&doc=code-doc%3Asrc%2Fpkg"
        f"&draft={DRAFT_ID}"
    )


async def test_reader_gets_unknown_states(world: World) -> None:
    world.reach, world.waiting = False, {"code-doc:src/pkg"}
    answer = await _call()
    assert answer.may_draft is False
    assert [t.state for t in answer.targets] == ["unknown", "unknown"]
    assert [t.draft_id for t in answer.targets] == ["", ""]
    assert world.states_read == []  # a reader's answer never says whether a draft waits


async def test_a_narrowed_maintainer_may_not_draft(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(handler, "request_narrowed", lambda: True)
    answer = await _call()
    assert answer.may_draft is False
    assert [t.state for t in answer.targets] == ["none", "none"]


async def test_drafts_read_failure_degrades(world: World) -> None:
    world.drafts_fail = True
    answer = await _call()
    assert (answer.may_draft, answer.degraded) == (True, ["drafts_unread"])
    assert [t.state for t in answer.targets] == ["unknown", "unknown"]


async def test_unverified_role_is_503(world: World) -> None:
    world.reach = None
    with pytest.raises(OverloadedError) as raised:
        await _call()
    assert raised.value.message == "couldn't check your role on acme/shop; retry"
    assert world.states_read == []


async def test_unindexed_file_has_no_targets(world: World) -> None:
    answer = await _call("src/pkg/storage/new.py")
    assert (answer.targets, answer.may_draft) == ([], True)
    assert world.states_read == []


async def test_a_scope_with_no_code_file_is_left_out(world: World) -> None:
    world.counts["src/pkg/storage/"] = (3, 0)
    assert _rows(await _call()) == [("src/pkg", "module", 6, "code-doc:src/pkg", "none")]


async def test_the_root_and_a_shallow_file(world: World) -> None:
    world.indexed = {"README.md", "src/a.py"}
    world.counts = {"": (40, 30), "src/": (9, 9)}
    assert _rows(await _call("README.md")) == [("", "directory", 40, "code-doc:/", "none")]
    assert (await _call("./README.md")).targets[0].command == (
        "loom docs from-code . --repo acme/shop"
    )
    assert _rows(await _call("src/a.py")) == [("src", "directory", 9, "code-doc:src", "none")]


async def test_unreadable_repository_is_404(world: World) -> None:
    with pytest.raises(NotFoundError) as missing:
        await _call(repo="acme/secret")
    assert missing.value.message == "No repository acme/secret here, or you can't read it."


async def test_a_missing_repository_whose_reduction_holds_an_at_sign_is_not_named(
    world: World,
) -> None:
    """Fails when the refusal names a reference by a reduction that holds an `@`: the
    text before it can be a part of a user info."""
    with pytest.raises(NotFoundError) as missing:
        await _call(repo="ci:made/up@git.example/acme/nothing")
    assert missing.value.message == "No repository of that name here, or you can't read it."


@pytest.mark.parametrize(
    "path",
    [
        "/srv/git/acme/nothing.git",
        "file:///srv/git/acme/nothing.git",
        "C:/Users/ci/acme/nothing",
    ],
)
async def test_a_missing_repository_named_by_a_path_on_the_machine_is_not_named(
    world: World, path: str
) -> None:
    """Fails when the refusal names a reference that is a path on the machine, plain, as
    a `file` URL or with a drive letter: it then holds a folder of the path."""
    with pytest.raises(NotFoundError) as missing:
        await _call(repo=path)
    assert missing.value.message == "No repository of that name here, or you can't read it."


# References that hold a percent-encoded `@`, `?` or `#`, with a scheme and without one.
ESCAPED_REFS = (
    "ssh://ci:made-up%40git.example/acme/nothing.git",
    "ci%40git.example:acme/nothing.git",
    "git.example/acme/nothing%3Fmade-up",
    "https://git.example/acme/nothing%23made-up",
)


@pytest.mark.parametrize("sent", ESCAPED_REFS)
async def test_a_missing_repository_named_with_a_percent_encoded_character_is_not_named(
    world: World, sent: str
) -> None:
    """Fails when the refusal, or the first line the ledger keeps of it, names a
    reference that holds a percent-encoded `@`, `?` or `#`: either then holds a part of
    the value sent."""
    with pytest.raises(NotFoundError) as missing:
        await _call(repo=sent)
    refusal = "No repository of that name here, or you can't read it."
    assert missing.value.message == refusal
    assert bounded_error(missing.value) == ("NotFoundError", refusal)


@pytest.mark.parametrize("path", [".", "/", "src/../a.py"])
async def test_a_path_that_names_no_file_is_refused(world: World, path: str) -> None:
    with pytest.raises(ValidationError):
        await _call(path)
