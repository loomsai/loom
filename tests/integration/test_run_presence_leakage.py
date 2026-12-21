"""Presence leakage suite: what people outside a run's namespace read of it.

A run in namespace N of a registered repository carries a unique nonce in its goal,
`doing`, last action, requirement text, check command and summary, and declared intent
summary, and chose presence. Four principals read it:

- (a) reads N: the whole run (the positive control, so an empty answer cannot pass);
- (b) is admin on the repository's code namespace, not on N: its presence fields alone;
- (c) reads the repository's code namespace only: overlaps that name only its own file
  or symbol, and no run;
- (d) reads neither: nothing at all.

No answer to (b), (c) or (d) may hold a nonce, a key outside its allow-list, or a run
whose person chose no presence. Under scope `readers` (c) reads presence; under `off`
neither (b) nor (c) reads anything. Each scope is set through `/v1/admin/settings.set`
and cleared after; the override is deployment-wide, so the file runs without `-n`.

A run of a restricted namespace in the same repository chose presence too, on the same
file and one of its own: no answer to (b), (c) or (d), at any scope, names it or its
namespace, nor answers an overlap on its own file.

The three runs are linked to merged pull request PR, which the PR ledger holds beside a
bare pull request no run is linked to, each with a stored review brief, and the shown
run to an open pull request with a stored brief of its head. `code.history`,
`code.review_brief` and `run.active` with `pr_number` answer (b) the shown run's
presence alone (`LINKED_PRESENCE_KEYS`, `ACTIVE_PRESENCE_KEYS`), (c) no run, as for the
bare pull request, and (d) nothing; a positive control reads both namespaces.

Needs LOOM_BASE_URL on a server with LOOM_AUTH_REQUIRED=true, and the ClickHouse
LOOM_CH_* names, where the repository is registered in a fresh org.
"""

from __future__ import annotations

import dataclasses
import json
import sys
import time
import typing
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.tasks.domain.run_visibility import (  # noqa: E402
    ACTIVE_PRESENCE_KEYS,
    HIDDEN_OVERLAP_KEYS,
    LINKED_PRESENCE_KEYS,
    PRESENCE_OVERLAP_KEYS,
)
from tests.integration import _in_process  # noqa: E402
from tests.integration._eventually import (  # noqa: E402
    overrides_adopted_sync,
    registry_change_adopted,
)
from tests.integration._resources import grant_rows, register_rows, unique_org  # noqa: E402

SHARED, QUIET, SYMBOL = "src/shared.py", "src/quiet.py", "pkg.shared_fn"
# The file only the run of the restricted namespace changes.
SEALED = "src/sealed.py"
# The merged pull request the three runs are linked to, a merged one no run is linked
# to, and an open one the shown run names.
PR, BARE, OPEN = 901, 902, 903
OPEN_HEAD = "f" * 40
# The task the shown run works on, which its presence does not show.
TASK = "task-1"


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    """A server that admits a call without a token has no boundary to check: the
    isolation gates run this file against one that enforces auth."""
    r = httpx.get(f"{control_plane_url}/v1/me/service_accounts", timeout=10.0)
    if r.status_code != 401:
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")


@dataclasses.dataclass
class _World:
    base: str
    org: str
    code_ns: str
    name: str  # owner/name
    remote: str
    rid: str
    nonce: str  # in every free-text field of the run, and its directory
    branch: str  # a presence field: shown to a maintainer, to no one else outside
    ns: str  # the run's namespace
    tokens: dict[str, str]
    namespaces: dict[str, str]
    shown: str = ""  # the run that chose presence
    quiet: str = ""  # the run that chose none
    sealed: str = ""  # the run of the restricted namespace, which chose presence
    runs: dict[str, str] = dataclasses.field(default_factory=dict)  # each principal's own

    def call(self, who: str, op: str, body: dict[str, Any]) -> httpx.Response:
        payload = {"org": self.org, "namespace": self.namespaces[who], **body}
        with httpx.Client(base_url=self.base, timeout=30.0) as c:
            return c.post(
                f"/v1/{op}", json=payload, headers={"Authorization": f"Bearer {self.tokens[who]}"}
            )

    def post(self, who: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = self.call(who, op, body)
        assert r.status_code == 200, f"{who} {op}: {r.status_code} {r.text[:300]}"
        return typing.cast("dict[str, Any]", r.json())


def _set_scope(base: str, mint: Callable[..., str], body: dict[str, Any]) -> None:
    operator = mint(
        org="*", namespaces=["*"], roles=["platform_admin"], subject="presence-operator"
    )
    with httpx.Client(timeout=30.0) as c:
        r = c.post(
            f"{base}/v1/admin/settings.set",
            json={"name": "run_presence_scope", **body},
            headers={"Authorization": f"Bearer {operator}"},
        )
    assert r.status_code == 200, r.text
    overrides_adopted_sync()


@pytest.fixture(scope="module")
def _built() -> typing.Iterator[list[_World]]:
    """The world the module's first test builds, its repository deactivated once the
    module's tests are done."""
    from server.code.store.index import CodeRepo

    built: list[_World] = []
    yield built
    for w in built:

        async def unregister(w: _World = w) -> None:
            await CodeRepo().deactivate_code_repo(w.org, w.code_ns)

        _in_process.run(unregister)


@pytest.fixture
def world(
    control_plane_url: str, mint_test_token: Callable[..., str], _built: list[_World]
) -> _World:
    """The module's world, built by its first test: `mint_test_token` is a fixture of
    each test, so the world is kept here rather than in a fixture of the module."""
    if not _built:
        _built.append(_build(control_plane_url, mint_test_token))
    return _built[0]


def _build(base: str, mint: Callable[..., str]) -> _World:
    """A repository of a fresh org registered at an indexed head with no file, the run
    that shows its presence and the one that does not, the run of a restricted namespace
    that shows its presence, and one run of each other principal in the repository."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.core.datetimes import naive_utc_now

    tag = uuid.uuid4().hex[:8]
    # The indexed head, and the merge commit of PR and BARE: a host with no mirror places
    # only the head itself inside it.
    head = uuid.uuid4().hex + "0" * 8
    org = unique_org("presence")
    code_ns, name = f"code-presence-{tag}", f"acme/presence-{tag}"
    remote = repo_registry.remote_for(name)
    rid = repo_tag(remote).removeprefix("repo:")
    nss = {
        "owner": f"team-{tag}",
        "a": f"team-{tag}",
        "full": f"team-{tag}",
        "b": f"maint-{tag}",
        "c": f"reader-{tag}",
        "d": f"other-{tag}",
        "vault": f"vault-{tag}",
    }

    def token(who: str, namespaces: list[str], role: str) -> str:
        return mint(
            org=org,
            subject=f"{who}-{tag}",
            namespaces=namespaces,
            roles=[role],
            ttl_seconds=1800,
            is_service_account=False,
        )

    tokens = {
        "owner": token("owner", [nss["owner"]], "writer"),
        "a": token("a", [nss["a"]], "viewer"),
        # Reads the run's namespace and the code index: the code answers' positive control.
        "full": token("full", [nss["full"], code_ns], "viewer"),
        "b": token("b", [code_ns, nss["b"]], "admin"),
        "c": token("c", [code_ns, nss["c"]], "writer"),
        "d": token("d", [nss["d"]], "writer"),
        # Names the restricted namespace and holds a direct grant on it: both factors.
        "vault": token("vault", [nss["vault"]], "writer"),
    }

    async def register() -> None:
        # The restricted namespace's directory row and its person's grant, before any
        # request names the org, so the server's first classification read holds them.
        # Under Postgres both live in Postgres heads; a ClickHouse row alone is never read.
        now = naive_utc_now().replace(microsecond=0)
        await register_rows(
            get_client(),
            [
                {
                    "org": org,
                    "namespace": nss["vault"],
                    "owner_email": f"vault-{tag}",
                    "description": "restricted runs",
                    "tags": [],
                    "active": True,
                    "kind": "memory",
                    "visibility": "private",
                    "classification": "restricted",
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        )
        await grant_rows(
            get_client(),
            [
                {
                    "org": org,
                    "namespace": nss["vault"],
                    "subject": f"vault-{tag}",
                    "role": "admin",
                    "granted_at": now,
                    "granted_by": "presence-suite",
                    "revoked_at": None,
                    "version": 1,
                    "status": "active",
                }
            ],
        )
        await repo_registry.insert_entry(
            org=org,
            namespace=code_ns,
            repo=name,
            branch="main",
            classification="standard",
            join_policy="approval",
            github_token="",
            path_prefixes=[],
            exclude=[],
            created_by="presence-suite",
        )
        await CodeRepo().set_state(org, code_ns, "git_head", head)
        await _ledger_and_briefs(org, code_ns, head)

    _in_process.run(register)
    registry_change_adopted(time.monotonic())
    w = _World(
        base,
        org,
        code_ns,
        name,
        remote,
        rid,
        uuid.uuid4().hex,
        f"feat/{uuid.uuid4().hex[:10]}",
        nss["owner"],
        tokens,
        nss,
    )
    n = w.nonce
    w.shown = w.post(
        "owner",
        "run.begin",
        {
            "agent": "claude",
            "goal": f"goal {n}",
            "repo": remote,
            "branch": w.branch,
            "presence": "on",
            "metadata": {"cwd": f"/home/owner/{n}"},
            "requirements": [{"id": "R1", "text": f"requirement {n}"}],
        },
    )["run_id"]
    w.post(
        "owner",
        "run.progress",
        {
            "run_id": w.shown,
            "turn_open": True,
            "signal_seq": 1,
            "doing": f"doing {n}",
            "last_action": f"action {n}",
            "pr_number": PR,
            "task_id": TASK,
            "checks": [
                {"name": "pytest", "result": "fail", "command": f"pytest {n}", "summary": f"s {n}"}
            ],
        },
    )
    w.post("owner", "run.progress", {"run_id": w.shown, "pr_number": OPEN})
    w.post(
        "owner",
        "run.intent",
        {
            "run_id": w.shown,
            "paths": [SHARED],
            "symbols": [SYMBOL],
            "source": "declared",
            "summary": f"plan {n}",
        },
    )
    w.quiet = w.post(
        "owner",
        "run.begin",
        {"agent": "claude", "goal": f"quiet {n}", "repo": remote, "presence": "off"},
    )["run_id"]
    w.post("owner", "run.intent", {"run_id": w.quiet, "paths": [QUIET]})
    w.post("owner", "run.progress", {"run_id": w.quiet, "pr_number": PR})
    w.sealed = w.post(
        "vault",
        "run.begin",
        {"agent": "claude", "goal": f"sealed {n}", "repo": remote, "presence": "on"},
    )["run_id"]
    w.post(
        "vault",
        "run.intent",
        {
            "run_id": w.sealed,
            "paths": [SHARED, SEALED],
            "source": "declared",
            "summary": f"sealed plan {n}",
        },
    )
    w.post("vault", "run.progress", {"run_id": w.sealed, "pr_number": PR})
    for who in ("b", "c", "d"):
        w.runs[who] = w.post(
            who,
            "run.begin",
            {"agent": "codex", "goal": f"{who}'s own work", "repo": remote, "presence": "off"},
        )["run_id"]
    return w


async def _ledger_and_briefs(org: str, code_ns: str, head: str) -> None:
    """PR and BARE in the PR ledger, both merged at the indexed head and changing SHARED,
    each with a stored brief, and a stored brief of OPEN's head."""
    from datetime import UTC, datetime, timedelta

    from server.code.app.index import review_brief as rb
    from server.code.app.index.review_brief_build import brief_row
    from server.code.store.index import CodeRepo
    from server.code.store.index.rows import pr_history_row

    merged_at = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(hours=1)
    repo = CodeRepo()
    await repo.insert_rows(
        "code_pr_history",
        [
            pr_history_row(
                org=org,
                namespace=code_ns,
                pr_number=number,
                title=f"Change the shared module {number}",
                body_excerpt="",
                author="dana",
                files=[SHARED],
                target_branch="main",
                opened_at=merged_at - timedelta(hours=2),
                merged_at=merged_at,
                merge_commit_sha=head,
            )
            for number in (PR, BARE)
        ],
    )

    def payload(number: int, **over: Any) -> dict[str, Any]:
        return {
            "v": rb.PAYLOAD_VERSION,
            "pr_number": number,
            "built_at": "2026-01-01T00:00:00Z",
            "sections": {
                "paths": rb.section(rb.SERVED, verdict="src", rows=[{"path": SHARED}]),
                "symbols": rb.section(rb.SERVED, verdict="touched", rows=[]),
            },
            **over,
        }

    await repo.insert_rows(
        "code_review_briefs",
        [
            brief_row(org, code_ns, payload(PR, merge_sha=head)),
            brief_row(org, code_ns, payload(BARE, merge_sha=head)),
            brief_row(
                org, code_ns, payload(OPEN, merge_sha=OPEN_HEAD, overlay=True, head_sha=OPEN_HEAD)
            ),
        ],
    )


def _clean(w: _World, answer: Any, *, presence: bool = False) -> str:
    """The answer as text, asserted to hold no nonce of the run, nothing of the run of the
    restricted namespace and, unless it may show the run's presence, nothing of the run
    at all."""
    text = json.dumps(answer)
    assert w.nonce not in text, text[:600]
    for named in (w.sealed, w.namespaces["vault"]):
        assert named not in text, f"{named} in {text[:600]}"
    if not presence:
        for named in (w.shown, w.quiet, w.ns, w.branch):
            assert named not in text, f"{named} in {text[:600]}"
    return text


def _intent(w: _World, who: str, *, presence: bool = False, **body: Any) -> list[dict[str, Any]]:
    answer = w.post(who, "run.intent", {"run_id": w.runs[who], **body})
    _clean(w, answer, presence=presence)
    return typing.cast("list[dict[str, Any]]", answer["overlaps"])


def test_a_reader_of_the_namespace_reads_the_whole_run(world: _World) -> None:
    answer = world.post("a", "run.active", {})
    by_id = {r["run_id"]: r for r in answer["runs"]}
    assert set(by_id) == {world.shown, world.quiet}
    assert world.nonce in by_id[world.shown]["goal"] and not by_id[world.shown]["presence_only"]
    # Neither the directory nor who sees it is shown on another person's run.
    assert "cwd" not in by_id[world.shown] and "visible_to" not in by_id[world.shown]
    got = world.post("a", "run.get", {"run_id": world.shown})
    assert got["found"] and got["visible_to"] is None and got["cwd"] is None


def test_the_runs_person_reads_who_sees_it(world: _World) -> None:
    got = world.post("owner", "run.get", {"run_id": world.shown})
    # The owner does not read the repository's code index; it is named all the same.
    assert got["visible_to"] == [
        {"kind": "you", "name": ""},
        {"kind": "namespace_readers", "name": world.ns},
        {"kind": "repo_maintainers", "name": world.name},
    ]
    assert got["cwd"] == f"/home/owner/{world.nonce}"
    (mine,) = [
        r for r in world.post("owner", "run.active", {})["runs"] if r["run_id"] == world.shown
    ]
    assert mine["visible_to"] == got["visible_to"] and mine["cwd"] == got["cwd"]


def test_a_maintainer_reads_only_the_presence_of_the_run(world: _World) -> None:
    for body in ({"repos": [world.name]}, {"my_repos": True}):
        answer = world.post("b", "run.active", body)
        _clean(world, answer, presence=True)
        others = [r for r in answer["runs"] if r["namespace"] == world.ns]
        assert [r["run_id"] for r in others] == [world.shown], body
        (row,) = others
        assert row["presence_only"] is True and set(row) <= ACTIVE_PRESENCE_KEYS
        assert (row["branch"], row["repo_id"]) == (world.branch, world.rid)
        assert row["checks"] == [{"name": "pytest", "latest": "fail", "streak": 1}]
        assert answer["repos_read"] == [
            {"repo": world.name, "repo_id": world.rid, "audience": "maintainer", "cause": ""}
        ]
        assert answer["presence_scope"] == "maintainers"
    overlaps = _intent(world, "b", presence=True, paths=[SHARED, QUIET])
    assert {o["run_id"] for o in overlaps} == {world.shown}
    for overlap in overlaps:
        assert overlap["presence_only"] is True and not overlap["hidden"]
        assert set(overlap) <= PRESENCE_OVERLAP_KEYS and "summary" not in overlap
    # The board: each run's files, and the overlap seen from both sides.
    answer = world.post("b", "run.active", {"repos": [world.name], "with_intents": True})
    _clean(world, answer, presence=True)
    by_id = {r["run_id"]: r for r in answer["runs"]}
    theirs, mine = by_id[world.shown]["intents"], by_id[world.runs["b"]]["intents"]
    assert (theirs["paths"], theirs["sample"]) == (1, [SHARED])
    assert set(theirs) == {"paths", "sample", "overlaps"}
    # Another test of this file may have added b's symbol: the file overlap is there.
    assert {(o["run_id"], o["presence_only"]) for o in theirs["overlaps"]} == {
        (world.runs["b"], False)
    }
    assert ("same_path", SHARED) in {(o["kind"], o["path"]) for o in theirs["overlaps"]}
    assert {(o["run_id"], o["presence_only"]) for o in mine["overlaps"]} == {(world.shown, True)}
    assert ("same_path", SHARED) in {(o["kind"], o["path"]) for o in mine["overlaps"]}
    assert all("summary" not in o for o in mine["overlaps"])


def test_a_reader_of_the_code_index_reads_overlaps_naming_only_its_own_side(
    world: _World,
) -> None:
    answer = world.post("c", "run.active", {"repos": [world.name], "with_intents": True})
    _clean(world, answer)
    assert answer["repos_read"] == [
        {"repo": world.name, "repo_id": world.rid, "audience": "reader", "cause": "not_maintainer"}
    ]
    overlaps = _intent(world, "c", paths=[SHARED, QUIET], symbols=[SYMBOL])
    hidden = [("same_path", SHARED, ""), ("same_symbol", "", SYMBOL)]
    assert sorted((o["kind"], o["path"], o["symbol"]) for o in overlaps) == hidden
    for overlap in overlaps:
        assert set(overlap) == HIDDEN_OVERLAP_KEYS and overlap["hidden"] is True
    # The board answers (c)'s own run the same hidden overlaps, once each, and lists
    # nothing of the run they meet.
    answer = world.post("c", "run.active", {"repos": [world.name], "with_intents": True})
    _clean(world, answer)
    (mine,) = answer["runs"]
    assert mine["run_id"] == world.runs["c"]
    overlaps = mine["intents"]["overlaps"]
    assert sorted((o["kind"], o["path"], o["symbol"]) for o in overlaps) == hidden
    for overlap in overlaps:
        assert set(overlap) == HIDDEN_OVERLAP_KEYS and overlap["hidden"] is True


def test_a_caller_who_reads_neither_reads_nothing(world: _World) -> None:
    answer = world.post("d", "run.active", {"repos": [world.remote], "my_repos": True})
    _clean(world, answer)
    assert [r["run_id"] for r in answer["runs"]] == [world.runs["d"]]
    assert [(r["audience"], r["cause"]) for r in answer["repos_read"]] == [("none", "no_access")]
    assert _intent(world, "d", paths=[SHARED, QUIET], symbols=[SYMBOL]) == []


def test_a_run_of_a_restricted_namespace_is_shown_to_no_one_outside_it(world: _World) -> None:
    """The run of the restricted namespace chose presence in the repository: its person
    reads it whole, and the maintainer and the reader of the code index read neither it
    nor an overlap on its own file."""
    (mine,) = world.post("vault", "run.active", {})["runs"]
    assert (mine["run_id"], mine["presence_only"]) == (world.sealed, False)
    for who in ("b", "c"):
        body = {"repos": [world.name], "my_repos": True, "with_intents": True}
        _clean(world, world.post(who, "run.active", body), presence=who == "b")
        assert _intent(world, who, presence=who == "b", paths=[SEALED]) == []


def test_the_scope_widens_to_readers_and_closes_with_off(
    world: _World, mint_test_token: Callable[..., str]
) -> None:
    _set_scope(world.base, mint_test_token, {"value": "readers"})
    try:
        answer = world.post("c", "run.active", {"repos": [world.name]})
        _clean(world, answer, presence=True)
        (row,) = [r for r in answer["runs"] if r["namespace"] == world.ns]
        assert row["run_id"] == world.shown and row["presence_only"] is True
        assert answer["presence_scope"] == "readers"
        overlaps = _intent(world, "c", presence=True, paths=[SHARED])
        assert [(o["run_id"], o["presence_only"]) for o in overlaps] == [(world.shown, True)]
        got = world.post("owner", "run.get", {"run_id": world.shown})
        assert got["visible_to"][-1] == {"kind": "repo_readers", "name": world.name}
        (row,) = _linked_presence(world, _history_rows(world, "c")[PR]["runs"])
        assert row["run_id"] == world.shown and set(row) <= LINKED_PRESENCE_KEYS
        _set_scope(world.base, mint_test_token, {"value": "off"})
        for who in ("b", "c"):
            answer = world.post(who, "run.active", {"repos": [world.name], "with_intents": True})
            _clean(world, answer)
            assert answer["presence_scope"] == "off"
            assert [r["cause"] for r in answer["repos_read"]] == ["scope_off"]
            assert _intent(world, who, paths=[SHARED, QUIET], symbols=[SYMBOL]) == []
        got = world.post("owner", "run.get", {"run_id": world.shown})
        assert [v["kind"] for v in got["visible_to"]] == ["you", "namespace_readers"]
        rows = _history_rows(world, "b")
        _clean(world, rows)
        assert rows[PR]["runs"] == []
        answer = _pr_runs(world, "b")
        _clean(world, answer)
        assert answer["runs"] == []
    finally:
        _set_scope(world.base, mint_test_token, {"clear": True})


def _history_rows(w: _World, who: str) -> dict[int, dict[str, Any]]:
    """`code.history` of SHARED as `who` reads it, by pull request."""
    answer = w.post(who, "code.history", {"namespace": w.code_ns, "path": SHARED})
    return {int(row["pr_number"]): row for row in answer["prs"]}


def _brief(w: _World, who: str, number: int) -> dict[str, Any]:
    body: dict[str, Any] = {"namespace": w.code_ns, "pr_number": number}
    if number == OPEN:
        diff = f"diff --git a/{SHARED} b/{SHARED}\n--- a/{SHARED}\n+++ b/{SHARED}\n"
        body |= {"open": True, "pr_head_sha": OPEN_HEAD, "pr_diff": diff + "@@ -1 +1 @@\n-x\n+y\n"}
    answer = w.post(who, "code.review_brief", body)
    assert answer["source"] == "precomputed", answer
    return answer


def _linked_presence(w: _World, answer: Any) -> list[dict[str, Any]]:
    """The answer's runs, asserted to hold nothing but the shown run's presence."""
    text = _clean(w, answer, presence=True)
    assert w.quiet not in text, text[:600]
    return typing.cast("list[dict[str, Any]]", answer)


def _pr_runs(w: _World, who: str, **body: Any) -> dict[str, Any]:
    """`run.active` with `pr_number` PR, the repository named by its remote, which carries
    its id: an owner/name resolves only for a caller who reads the code index."""
    return w.post(who, "run.active", {"repos": [w.remote], "pr_number": PR, **body})


def test_a_reader_of_both_namespaces_reads_the_linked_runs_whole(world: _World) -> None:
    rows = _history_rows(world, "full")
    by_id = {r["run_id"]: r for r in rows[PR]["runs"]}
    assert set(by_id) == {world.shown, world.quiet}
    assert world.nonce in by_id[world.shown]["goal"] and rows[BARE]["runs"] == []
    by_id = {r["run_id"]: r for r in _brief(world, "full", PR)["runs"]}
    assert set(by_id) == {world.shown, world.quiet}
    assert world.nonce in by_id[world.shown]["requirements"][0]["text"]
    answer = _pr_runs(world, "a")
    assert {r["run_id"] for r in answer["runs"]} == {world.shown, world.quiet}


def test_a_maintainer_reads_the_presence_of_a_linked_run_it_cannot_read(world: _World) -> None:
    rows = _history_rows(world, "b")
    (row,) = _linked_presence(world, rows[PR]["runs"])
    assert row["run_id"] == world.shown and row["presence_only"] is True
    assert set(row) <= LINKED_PRESENCE_KEYS and "goal" not in row and "agent" not in row
    assert rows[BARE]["runs"] == []
    for number in (PR, OPEN):
        brief = _brief(world, "b", number)
        (run,) = _linked_presence(world, brief["runs"])
        assert (run["run_id"], run["pr_number"], run["presence_only"]) == (
            world.shown,
            number,
            True,
        )
        assert set(run) <= LINKED_PRESENCE_KEYS
        assert run["requirements"] == [{"id": "R1", "covered": False}]
        assert run["checks"] == [{"name": "pytest", "latest": "fail", "streak": 1}]
        assert brief["sections"].get("rationale", {}).get("run_rows", []) == []
    answer = _pr_runs(world, "b")
    _linked_presence(world, answer)
    (row,) = [r for r in answer["runs"] if r["namespace"] == world.ns]
    assert (row["run_id"], row["presence_only"], row["pr_numbers"]) == (world.shown, True, [PR])
    assert set(row) <= ACTIVE_PRESENCE_KEYS and row["branch"] == world.branch
    assert answer["repos_read"][0]["cause"] == "pr_filter"
    # Presence does not show a run's task, so a task filter lists no presence row, while a
    # reader of the run's namespace still gets the run under it.
    filtered = _pr_runs(world, "b", task_id=TASK)
    assert [r for r in filtered["runs"] if r["namespace"] == world.ns] == []
    assert [r["run_id"] for r in _pr_runs(world, "a", task_id=TASK)["runs"]] == [world.shown]


def test_a_reader_of_the_code_index_reads_a_linked_run_as_no_run(world: _World) -> None:
    rows = _history_rows(world, "c")
    _clean(world, rows)
    assert rows[PR]["runs"] == rows[BARE]["runs"] == []
    assert set(rows[PR]) == set(rows[BARE])
    linked, bare = _brief(world, "c", PR), _brief(world, "c", BARE)
    _clean(world, [linked, _brief(world, "c", OPEN)])
    assert linked["runs"] == bare["runs"] == []
    assert set(linked) == set(bare) and linked.get("degraded") == bare.get("degraded")
    answer = _pr_runs(world, "c")
    _clean(world, answer)
    assert answer["runs"] == []


def test_a_caller_who_reads_neither_reads_no_linked_run(world: _World) -> None:
    for op, body in (
        ("code.history", {"path": SHARED}),
        ("code.review_brief", {"pr_number": PR}),
    ):
        r = world.call("d", op, {"namespace": world.code_ns, **body})
        assert r.status_code == 403, f"{op}: {r.status_code} {r.text[:300]}"
        _clean(world, r.text)
    answer = _pr_runs(world, "d")
    _clean(world, answer)
    assert answer["runs"] == []
