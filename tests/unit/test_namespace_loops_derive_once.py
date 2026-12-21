"""A call or a pass that asks about one namespace at a time derives the configured
repositories once.

Deriving the configured entries parses the operator's configuration and takes a
`realpath` and a `stat` of every entry's clone directory. A lookup of one namespace (its
entry, its trunk, whether it is restricted, the tracker bound to it) derives them all,
so a call that asks it of each namespace a token names, each grant a token inherits,
each file a push changed, each repository of a pass or each code name of a document
costs those items times the entries on the event loop.

The entries, the directory and the caller are those of
`test_repo_listings_derive_once.py`: the real configuration parse and the real gate over
two orgs, repositories of several branches, a branch added from the Repositories page,
and entries the caller may only ask to join or may not see. Each answer is asserted
beside its derivation count.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, service_accounts, sharing
from server.auth.jwt import AuthInfo
from server.code.app import backport, memory_links
from server.code.app import symbol as code_symbol
from server.code.app.index import risk_fit
from server.code.domain.declaration import fingerprint_version
from server.code.domain.index import repos
from server.code.workers import backport_gaps, graph_stats
from server.core import grant_cache
from server.identity.api.models import NamespaceListInput, NamespaceListMineInput
from server.identity.app import me_service_accounts as tokens
from server.identity.app import namespace as namespace_app
from server.identity.app import namespace_kinds, namespace_membership
from server.identity.store import grants as grants_store
from server.insights.app import admin_routes
from server.insights.app.admin_models import TokenMintInput
from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.app import (
    code_link_pass,
    code_link_policy,
    code_link_reads,
    code_link_recheck,
    code_link_rehash,
    code_links,
    decision_extract,
    for_file,
)
from server.memory.store.code_links import LinkRow, link_row
from server.operations.base import Role, grant_rank
from server.settings import settings
from server.tracker.app import binding
from tests.unit import test_code_backport_gaps as gap_fixtures
from tests.unit import test_decision_extract as extract_fixtures
from tests.unit import test_memory_for_file as file_fixtures
from tests.unit import test_repo_listings_derive_once as listings
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

derivations = listings.derivations
_memory, _tag = listings._memory, listings._tag

OWNER = "alice"
# what a token is minted for: a memory namespace, two repositories and a restricted one
NAMED = ["notes", "code-widgets", "code-gears-25-8", "code-safe"]
# a token for every namespace of its creator, which saves to the one named before `*`
HOME_THEN_ALL = ["notes", "*"]


class _TokenStore:
    """The token list and the directory a mint reads: no token, no saved pick, and the
    owner's grant on each namespace of `NAMED`."""

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        return None

    async def query_all(self, sql: str, **_: Any) -> list[dict[str, Any]]:
        return []

    async def query_one(self, sql: str, **kw: Any) -> dict[str, Any] | None:
        if "max(version)" in sql:  # a new token's version, past its name's rows
            return {"v": time.time_ns()}
        if "FROM loom.namespace_grants FINAL" in sql and kw["params"]["ns"] in NAMED:
            return {"role": "writer"}
        return None


@pytest.fixture(autouse=True)
def kinds_unread() -> Iterator[None]:
    """No namespace kind is read yet, and the kinds a mint or a file lookup reads are
    dropped after it: they are kept per org for 30 s."""
    namespace_kinds.reset_cache()
    yield
    namespace_kinds.reset_cache()


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    """`OWNER` signed in to the dashboard as an admin of org `o`, a writer of every
    namespace of `NAMED`; the grant rows a mint writes."""
    granted: list[list[dict[str, Any]]] = []

    async def grant_role_for(org: str, ns: str, subject: str) -> Role | None:
        return Role.WRITER if (org, subject) == ("o", OWNER) and ns in NAMED else None

    async def grant_rows(org: str, subject: str) -> grant_cache.GrantMap:
        held = NAMED if (org, subject) == ("o", OWNER) else []
        return grant_cache.GrantMap(ranks=dict.fromkeys(held, grant_rank("writer")))

    async def account_active(org: str, creator: str) -> bool:
        return True

    async def insert_rows(rows: list[dict[str, Any]], **_: Any) -> None:
        granted.append(rows)

    caller = AuthInfo(
        subject=OWNER,
        org="o",
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
        token_id="login-1",
        session_id="s1",
        first_party=True,
        issued_at=int(time.time()),
    )
    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    monkeypatch.setattr(grant_cache, "_read", grant_rows)
    monkeypatch.setattr("server.auth.delegation.creator_account_active", account_active)
    for module in ("server.core.ch", "server.observability.audit"):
        monkeypatch.setattr(f"{module}.get_client", lambda: _TokenStore())
    monkeypatch.setattr(grants_store, "insert_rows", insert_rows)
    monkeypatch.setattr(binding, "refresh_overrides", AsyncMock())  # no maintainer's link
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    monkeypatch.setattr("server.auth.bearer.verify_bearer", AsyncMock(return_value=caller))
    return granted


def _request(body: dict[str, Any]) -> Any:
    async def read() -> dict[str, Any]:
        return body

    return SimpleNamespace(
        headers={"Authorization": "Bearer t"}, state=SimpleNamespace(), json=read
    )


async def _own_token(create: Any = tokens.me_service_accounts_create) -> dict[str, Any]:
    body = {"name": "ci", "namespaces": NAMED, "role": "viewer"}
    result: dict[str, Any] = await create(_request(body), body)
    return result


async def test_a_token_reads_the_namespaces_it_names_and_is_granted_the_restricted_one(
    derivations: list[int], owner: list[list[dict[str, Any]]]
) -> None:
    out = await _own_token()
    assert out["namespaces"] == NAMED
    assert out["ns_roles"] == dict.fromkeys(NAMED, "viewer")
    assert out["restricted_namespaces"] == ["code-safe"]
    assert [(r["namespace"], r["role"]) for rows in owner for r in rows] == [
        ("code-safe", "viewer")
    ]


@pytest.mark.parametrize(
    "create", [tokens.me_service_accounts_create, tokens.me_personal_tokens_create]
)
async def test_a_token_mint_derives_the_configured_entries_once(
    create: Any, derivations: list[int], owner: list[list[dict[str, Any]]]
) -> None:
    """Each namespace the token names is asked whether it is restricted, for its role
    and whether it is a repository, and each restricted one for the tracker bound to it."""
    await _own_token(create)
    assert derivations == [1], f"one mint derived the operator's entries {derivations[0]} times"


async def _admin_token(namespaces: list[str] = NAMED, role: str = "viewer") -> Any:
    body = {"name": "ci", "org": "o", "namespaces": namespaces, "roles": [role]}
    return await admin_routes.admin_token_mint(_request(body), TokenMintInput(**body))


async def test_an_admins_token_reads_the_namespaces_it_names(
    derivations: list[int], owner: list[list[dict[str, Any]]]
) -> None:
    out = await _admin_token()
    assert out.namespaces == NAMED and out.roles == ["viewer"]
    assert [(r["namespace"], r["role"]) for rows in owner for r in rows] == [
        ("code-safe", "viewer")
    ]


async def test_an_admins_token_for_every_namespace_saves_to_the_one_named_before_the_star(
    derivations: list[int], owner: list[list[dict[str, Any]]]
) -> None:
    out = await _admin_token(HOME_THEN_ALL, "writer")
    assert out.namespaces == HOME_THEN_ALL and out.saves_to == "notes"
    assert [r for rows in owner for r in rows] == []  # no restricted namespace is named


@pytest.mark.parametrize(("namespaces", "role"), [(NAMED, "viewer"), (HOME_THEN_ALL, "writer")])
async def test_an_admins_token_mint_derives_the_configured_entries_once(
    namespaces: list[str], role: str, derivations: list[int], owner: list[list[dict[str, Any]]]
) -> None:
    """Each namespace the token names is asked whether it is restricted and whether it
    is a repository, and the one named before `*` for its kind."""
    await _admin_token(namespaces, role)
    assert derivations == [1], f"one mint derived the operator's entries {derivations[0]} times"


# the namespaces the creator of a token holds a grant on
HELD = (
    "notes",
    "code-widgets",
    "code-widgets-26-1",
    "code-gears-25-8",
    "code-safe",  # restricted by its entry
    "code-vault",  # restricted by its entry and closed
)


async def _listed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, bool]]:
    """(namespace, kind, inherited) of what a token that reads as its creator lists."""

    def grants(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if OWNER not in params.get("subs", []):
            return []
        return [
            {
                "namespace": ns,
                "role": "viewer",
                "status": "active",
                "joined_at": datetime(2026, 1, 1),
                "visibility": "private",
                "kind": "",
                "title": "",
                "description": "",
                "is_new": 0,
            }
            for ns in HELD
        ]

    async def creator(org: str, subject: str, ch: Any = None) -> str:
        return OWNER

    ch = RecordingCH(strict=False).on("lower(g.subject) IN", grants)
    ch.install(monkeypatch, "server.identity.app.namespace_membership")
    monkeypatch.setattr(service_accounts, "inheriting_creator", creator)
    token = principal(Role.VIEWER, org="o", namespaces=("scratch",), subject="sa:ci")
    with acting_as(token):
        out = await namespace_membership.handle_namespace_list_mine(NamespaceListMineInput(org="o"))
    return [(r.namespace, r.kind, r.inherited) for r in out.rows]


async def test_a_token_lists_its_creators_namespaces_but_no_restricted_one(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _listed(monkeypatch) == [
        ("scratch", "memory", False),
        ("notes", "memory", True),
        ("code-widgets", "code", True),
        ("code-widgets-26-1", "code", True),
        ("code-gears-25-8", "code", True),
    ]


async def test_a_tokens_namespace_list_derives_the_configured_entries_once(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each grant the token inherits is asked whether its entry is restricted."""
    await _listed(monkeypatch)
    assert derivations == [1], f"one listing derived the operator's entries {derivations[0]} times"


# the namespaces of org `o` restricted by their directory row; `code-safe` and
# `code-vault` are restricted by their entry
ROW_RESTRICTED = ("crypt", "vault")


def _registry_row(namespace: str) -> dict[str, Any]:
    """The directory row of a standard namespace, as `namespace.list` reads it."""
    return {
        "namespace": namespace,
        "kind": "memory",
        "owner_email": OWNER,
        "description": "",
        "tags": [],
        "active": 1,
        "conflict_threshold": None,
        "created_at": datetime(2026, 1, 1),
        "updated_at": datetime(2026, 1, 1),
    }


async def _org_listed(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[str]]:
    """(the namespaces `namespace.list` answers, the ones its statement leaves out) for
    an org admin of `o` whose claim is every name. The directory's rows are the test's,
    and the caller reads no collection."""
    ch = RecordingCH(strict=False)
    ch.on(
        "classification = 'restricted' AS restricted",
        [{"namespace": ns, "restricted": 1, "closed": 0} for ns in ROW_RESTRICTED],
    )
    ch.on("ORDER BY namespace", [_registry_row("billing"), _registry_row("notes")])
    ch.install(monkeypatch, "server.identity.app.namespace")
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=[]))
    admin = principal(
        Role.ORG_ADMIN, org="o", namespaces=("*",), subject=OWNER, service_account=False
    )
    with acting_as(admin):
        out = await namespace_app.handle_namespace_list(NamespaceListInput(org="o"))
    (statement,) = ch.statements("ORDER BY namespace")
    return [r.namespace for r in out.rows], statement.params["ns_hidden"]


async def test_an_org_listing_leaves_out_each_restricted_namespace_its_caller_may_not_read(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two restricted by their entry and the two restricted by their directory row."""
    assert await _org_listed(monkeypatch) == (
        ["billing", "notes"],
        ["code-safe", "code-vault", "crypt", "vault"],
    )


async def test_an_org_listing_derives_the_configured_entries_once(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restricted names, then each is asked of the gate, which asks for its
    classification and whether it is a repository."""
    await _org_listed(monkeypatch)
    assert derivations == [1], f"one listing derived the operator's entries {derivations[0]} times"


WHO = {"agent": "a", "user_id": "-", "session_id": "-"}
CODE_SYMBOL = code_symbol.handle_code_symbol  # the handler, before a test's world replaces it


def _file_link(head: dict[str, Any], cns: str, path: str, **fields: Any) -> LinkRow:
    """A link made from `head` as it is now, to the file `path` of `cns`."""
    return link_row(
        namespace=head["namespace"],
        memory_key=head["memory_key"],
        memory_id=head["mid"],
        code_namespace=cns,
        inputs_hash=code_link_reads.memory_inputs(head, cns),
        path=path,
        complete=1,
        **WHO,
        **fields,
    )


async def _file_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple[list[str], list[str]]], list[tuple[str, str, str]]]:
    """(trunks, memory namespaces) of each read of the links to a file, and (namespace,
    key, code state) of each hit, for a pre-edit lookup from a checkout of `acme/widgets`
    that also names a branch of it and a repository the caller may not read. Two of the
    caller's memories are linked to the file and name it nowhere else: one in the trunk
    of `acme/widgets`, one in the trunk of that repository."""
    asked: list[tuple[list[str], list[str]]] = []
    heads = [
        _memory("retries", "The reader retries twice.", "acme/widgets"),
        _memory("gears", "The reader feeds the gears.", "acme/gears"),
    ]
    links = [
        _file_link(h, cns, "src/io/reader.py", state="fresh")
        for h, cns in zip(heads, ("code-widgets", "code-gears"), strict=True)
    ]

    async def for_paths(org: str, trunks: list[str], paths: list[str], **kw: Any) -> list[LinkRow]:
        asked.append((trunks, kw["namespaces"]))
        return links

    async def heads_by_identity(org: str, idents: list[Any], *, scope: Any) -> list[dict[str, Any]]:
        return heads

    def linked(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The rows of one namespace among the linked memories the statement names."""
        return [
            file_fixtures._row(
                h["memory_key"], json.dumps(h["value"]), tags=h["tags"], matched_files=[]
            )
            for h in heads
            if h["mid"] in params["linked"] and h["namespace"] == params.get("ns")
        ]

    ch = listings._directory().on("memory_id IN {linked:Array(UUID)}", linked)
    ch.install(monkeypatch, "server.memory.app.for_file")
    monkeypatch.setattr(code_link_reads.store, "for_paths", for_paths)
    monkeypatch.setattr(code_link_reads.store, "heads_by_identity", heads_by_identity)
    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", "all_mine")
    me = principal(
        Role.VIEWER,
        org="o",
        namespaces=("personal", "notes"),
        subject=listings.ME,
        service_account=False,
    )
    with acting_as(me):
        out = await for_file.handle_memory_for_file(
            MemoryForFileInput(
                org="o",
                namespace="personal",
                path="src/io/reader.py",
                tags=[_tag("acme/widgets")],
                extra_namespaces=["code-widgets-26-1", "code-gears"],
            )
        )
    return asked, [(h.namespace, h.memory_key, h.code_state) for h in out.hits]


async def test_a_file_lookup_serves_the_links_in_the_trunks_the_caller_may_read(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The links of the request's namespaces and of the caller's other namespaces are
    read in the trunk of each extra namespace, for the memories of those the caller may
    read. A link in a trunk the caller may not read is dropped: the memory it alone
    reaches is not a hit."""
    asked, hits = await _file_lookup(monkeypatch)
    trunks = ["code-widgets", "code-gears"]
    # the two reads run side by side: which one reaches the store first is not the answer
    assert sorted(asked) == [(trunks, ["notes"]), (trunks, ["personal", "code-widgets-26-1"])]
    assert hits == [("personal", "retries", "fresh")]


async def test_a_file_lookup_derives_the_configured_entries_once(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each extra namespace is asked for its gate and its trunk, each link for the
    trunk its memory names, and each trunk for its gate."""
    await _file_lookup(monkeypatch)
    assert derivations == [1], f"one lookup derived the operator's entries {derivations[0]} times"


async def _mined(monkeypatch: pytest.MonkeyPatch) -> tuple[str, list[str]]:
    """(why it did not run, the namespace of each decision recorded) for one document
    of a branch's code namespace, mined for its repository as the operator. The model,
    the document and the memory writes are the test's; the code names are looked up
    by `code.symbol` itself, in an index that holds none."""
    world = extract_fixtures._World(monkeypatch, [extract_fixtures._candidate()])
    monkeypatch.setattr(code_symbol, "handle_code_symbol", CODE_SYMBOL)
    report = await decision_extract.extract_document(
        "o", "code-widgets-26-1", "doc.md", dry_run=False, repo="acme/widgets"
    )
    return report.error, [r.namespace for r in world.recorded]


async def test_a_documents_decisions_are_recorded_in_its_repositorys_trunk(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _mined(monkeypatch) == ("", ["code-widgets"])


async def test_a_documents_extraction_derives_the_configured_entries_once(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The document's namespace and the repository are each asked for their trunk and
    their gate, and each code name it mentions is looked up in the trunk."""
    await _mined(monkeypatch)
    assert derivations == [1], (
        f"one extraction derived the operator's entries {derivations[0]} times"
    )


# the tracker namespace bound to the entries of two repositories
BOUND = json.dumps({"code-widgets*": "tracker-widgets", "code-gears*": "tracker-gears"})


class _State:
    """Code index state with no stored fit, and a head for every namespace."""

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "h" if key == "git_head" else ""

    async def set_state(self, *_: Any, **__: Any) -> None:
        return None


async def _refitted(
    monkeypatch: pytest.MonkeyPatch, derivations: list[int]
) -> tuple[list[tuple[str, str]], int]:
    """The (org, tracker namespace) whose outcomes the risk refit read, one per bound
    entry, and the entries it skipped, in one pass over every entry. `derivations`
    counts from the refit's start."""
    read: list[tuple[str, str]] = []

    async def outcomes(org: str, tracker_ns: str, months: int) -> list[dict[str, Any]]:
        read.append((org, tracker_ns))
        return []

    monkeypatch.setattr(settings, "tracker_code_namespace_bindings_json", BOUND)
    monkeypatch.setattr(binding, "refresh_overrides", AsyncMock())  # no maintainer's link
    monkeypatch.setattr("server.code.store.index.CodeRepo", _State)
    monkeypatch.setattr(risk_fit, "_tracker_outcomes", outcomes)
    entries = repos.configured_repos()
    derivations[0] = 0
    result = graph_stats.CodeGraphStatsResult()
    await graph_stats._refit_jit_risk(entries, result)
    return read, result.jit_risk_skipped


async def test_a_risk_refit_reads_the_tracker_bound_to_each_entry(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry no tracker is bound to is skipped, and so is one whose tracker has too
    few outcomes to fit."""
    read, skipped = await _refitted(monkeypatch, derivations)
    assert read == [*[("o", "tracker-widgets")] * 3, *[("o", "tracker-gears")] * 2]
    assert skipped == len(listings.ENTRIES) + 1  # and the branch added from the page


async def test_a_risk_refit_derives_the_configured_entries_once(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each entry is asked for the tracker bound to it, and that tracker whether it is
    restricted."""
    await _refitted(monkeypatch, derivations)
    assert derivations == [1], f"one refit derived the operator's entries {derivations[0]} times"


class _Fixes:
    """A code index with two labelled fixes in each trunk's window, and its head."""

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "a" * 40 if key == "git_head" else ""

    async def labelled_fixes_in_window(self, org: str, ns: str, **_: Any) -> list[dict[str, Any]]:
        return [
            {
                "pr_number": n,
                "title": f"Fix {n}",
                "merged_at": gap_fixtures.NOW,
                "labels": ["pr-must-backport"],
                "merge_commit_sha": b"\xaa" * 20,
            }
            for n in (101, 102)
        ]


async def _gap_pass(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, str, str]]:
    """(trunk, fix, branch namespace, branch) of each row one nightly pass writes. The
    fix's read is the test's: it asks the configuration for the trunk's release
    branches and their refs, as the composed read does, and finds a gap in each."""

    async def read_fix(req: Any) -> Any:
        mirror, refs = backport.branch_refs(req.org, req.namespace)
        branches = backport.resolve_branches(req.org, req.namespace, [])
        assert await binding.authorized_tracker_namespace(req.org, req.namespace)
        return SimpleNamespace(
            branches=[
                {"namespace": ns, "branch": refs[ns], "verdict": "gap", "epistemic": "exact"}
                for ns, _ in branches
            ],
            fix={},
            causes=[],
            tracker_unavailable=False,
        )

    monkeypatch.setattr(settings, "tracker_code_namespace_bindings_json", BOUND)
    monkeypatch.setattr(binding, "refresh_overrides", AsyncMock())  # no maintainer's link
    monkeypatch.setattr(settings, "code_backport_gaps_pace_s", 0.0)
    written = gap_fixtures._GapsRepo()
    result = backport_gaps.BackportGapsResult()
    await backport_gaps._run(
        result,
        now=gap_fixtures.NOW,
        repo=written,
        code_repo=_Fixes(),
        source_factory=lambda org, ns: gap_fixtures._WantedSource([]),
        runner=read_fix,
    )
    assert not result.errors, result.errors
    return [
        (r["code_namespace"], r["pr_number"], r["branch_namespace"], r["branch"])
        for rows in written.inserted
        for r in rows
    ]


async def test_a_backport_gap_pass_writes_a_row_for_each_release_branch_of_each_trunk(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The trunks with a standard release branch, in each org; the page's branch is a
    release of `acme/widgets` too."""
    widgets = [
        ("code-widgets-26-2", "26.2"),
        ("code-widgets-26-1", "26.1"),
        ("code-widgets-25-3", "25.3"),
    ]
    assert await _gap_pass(monkeypatch) == [
        *[("code-widgets", pr, ns, b) for pr in (101, 102) for ns, b in widgets],
        *[("code-gears", pr, "code-gears-25-8", "25.8") for pr in (101, 102)],
    ]


async def test_a_backport_gap_pass_derives_the_configured_entries_once(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each trunk is asked for the tracker bound to it, and each fix for its trunk's
    release branches, their refs and that tracker again."""
    await _gap_pass(monkeypatch)
    assert derivations == [1], f"one pass derived the operator's entries {derivations[0]} times"


# the files one push to `acme/widgets` changed, each with a memory linked to it
PUSHED = ["src/io/reader.py", "src/io/writer.py", "src/plan.py"]


async def _rechecked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, str]]:
    """(path, definition, the commit it was checked at) of each link the recheck of
    `code-widgets` leaves after its index moved from `h1` to `h2`, as `code.refresh`
    asks for it: each memory names `retry_limit` and is linked to a file that defines
    it since the push. The mirror, the link store and the index's heads are the test's."""
    heads = [
        _memory(f"m{i}", "`retry_limit` caps the retries.", "acme/widgets")
        | {"org": "o", "status": "active", "tombstoned_at": None}
        for i in range(len(PUSHED))
    ]
    links = [
        _file_link(
            h,
            "code-widgets",
            path,
            org="o",
            state="fresh",
            checked_commit="h1",
            fingerprint_version=fingerprint_version(),
        )
        for h, path in zip(heads, PUSHED, strict=True)
    ]
    written: list[LinkRow] = []
    state = {"git_head": "h2"}

    async def git_ok(*_: Any, **__: Any) -> bool:
        return True

    async def diff(git_dir: str, base: str, head: str) -> dict[str, str]:
        return {p: p for p in PUSHED}

    async def rev_list(git_dir: str, *args: str) -> str:
        return ""

    async def blob(git_dir: str, commit: str, path: str, **_: Any) -> bytes:
        return b"retry_limit = 2\n\n\ndef read():\n    return retry_limit\n"

    async def cursor(name: str, *, namespace: str) -> str:
        return ""

    async def pending(*_: Any, **__: Any) -> tuple[list[Any], None]:
        return [], None

    async def for_paths(org: str, cns: list[str], paths: list[str]) -> list[LinkRow]:
        return [a for a in links if a["path"] in paths]

    async def memory_heads(org: str, ids: list[str]) -> list[dict[str, Any]]:
        return [h for h in heads if h["mid"] in ids]

    async def none(*_: Any, **__: Any) -> list[Any]:
        return []

    async def no_policy(org: str, namespaces: list[str]) -> dict[str, str]:
        return {}

    async def insert(rows: list[LinkRow]) -> None:
        written.extend(rows)

    @contextlib.asynccontextmanager
    async def lease(name: str, **_: Any) -> AsyncIterator[None]:
        yield

    class Index:
        async def get_state(self, org: str, ns: str, key: str) -> str:
            return state.get(key, "h1")

        async def set_state(self, org: str, ns: str, key: str, value: str) -> None:
            state[key] = value

    store, git = code_links.store, memory_links.gitrepo
    monkeypatch.setattr(settings, "memory_code_links_enabled", True)
    monkeypatch.setattr(memory_links, "CodeRepo", Index)
    monkeypatch.setattr(memory_links, "link_cursor", cursor)
    monkeypatch.setattr(memory_links, "set_link_cursor", AsyncMock())
    monkeypatch.setattr(memory_links, "candidates", none)  # the index names no definition
    for name, read in (("is_ancestor", git_ok), ("has_commit", git_ok), ("file_at", blob)):
        monkeypatch.setattr(git, name, read)
    monkeypatch.setattr(git, "diff_paths_renamed", diff)
    monkeypatch.setattr(git, "run", rev_list)
    monkeypatch.setattr(code_link_pass.repository_locks, "lease", lease)
    monkeypatch.setattr(store, "code_namespaces", AsyncMock(return_value=[("o", "code-widgets")]))
    monkeypatch.setattr(store, "pending", pending)
    monkeypatch.setattr(store, "for_paths", for_paths)
    monkeypatch.setattr(store, "memory_heads", memory_heads)
    for name in ("lost", "for_memories"):
        monkeypatch.setattr(store, name, none)
    monkeypatch.setattr(store, "code_change_policies", no_policy)
    monkeypatch.setattr(store, "insert", insert)
    monkeypatch.setattr(code_link_rehash, "refingerprint", AsyncMock())
    monkeypatch.setattr(code_link_policy, "apply_policies", AsyncMock())
    result = await code_link_recheck.recheck_repository("o", "code-widgets")
    assert result is not None and not result.errors, result
    return [
        (a["path"], a["qualified_name"], a["checked_commit"])
        for a in written
        if a["tombstoned_at"] is None
    ]


async def test_a_refresh_links_each_memory_to_the_definition_its_file_now_holds(
    derivations: list[int], mirror_here: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert await _rechecked(monkeypatch) == [
        ("src/io/reader.py", "src.io.reader::retry_limit", "h2"),
        ("src/io/writer.py", "src.io.writer::retry_limit", "h2"),
        ("src/plan.py", "src.plan::retry_limit", "h2"),
    ]


async def test_a_refreshs_link_recheck_derives_the_configured_entries_once(
    derivations: list[int], mirror_here: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mirror check, each git read and each file read asks for the repository's
    entry, and each link it moves for the trunk its memory names."""
    await _rechecked(monkeypatch)
    assert derivations == [1], f"one recheck derived the operator's entries {derivations[0]} times"
