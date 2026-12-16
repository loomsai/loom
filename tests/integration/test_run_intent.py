"""`run.intent` end to end: a run records the files and symbols it is changing and hears
of the other active runs on the same code.

Pins: two runs declaring one symbol overlap on it; a call that names no run records
under the run its `X-Loom-Run-Id` header claims, and with neither the call is refused; a
run that completed is no longer an overlap; a lockfile is never recorded; `run.get`
reads back every key a run recorded, and the rows the code index placed only to a reader
of that index; an edited call answers no trunk changes.

The HTTP cases need LOOM_BASE_URL. The code-index cases run the handler in this process
on the store LOOM_CH_HOST names: they index two files of a repository and seed its PR
ledger in a fresh org, with the repository registry answering for that org, since the
server's own fixture repository holds no index or PR ledger in this environment.
"""

from __future__ import annotations

import sys
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

REPO = "github.com/acme/billing"


@pytest.fixture
async def team(control_plane_url: str, mint_test_token: Callable[..., str]) -> Any:
    """Two agents of one org and namespace, and the token they share."""
    from loom import Agent

    org = unique_org("run-intent")
    token = mint_test_token(org=org, namespaces=["ns"])
    async with (
        Agent(org=org, namespace="ns", agent="a", base_url=control_plane_url, api_key=token) as a,
        Agent(org=org, namespace="ns", agent="b", base_url=control_plane_url, api_key=token) as b,
    ):
        yield SimpleNamespace(a=a, b=b, org=org, token=token, url=control_plane_url)


async def _begun(agent: Any, branch: str, **fields: Any) -> str:
    begun = await agent.run.begin(goal="Split invoices", repo=REPO, branch=branch, **fields)
    return str(begun["run_id"])


@pytest.mark.asyncio
async def test_two_runs_declaring_one_symbol_overlap_on_it(team: Any) -> None:
    first = await _begun(team.a, "feat/split")
    second = await _begun(team.b, "feat/totals")
    mine = await team.a.run.intent(
        first, symbols=["pkg.Invoice"], summary="split Invoice into two", source="declared"
    )
    assert (mine["recorded"], mine["overlaps"], mine["cause"]) == (1, [], "repo_not_indexed")
    theirs = await team.b.run.intent(second, symbols=["pkg.Invoice"], source="declared")
    (overlap,) = theirs["overlaps"]
    assert (overlap["kind"], overlap["symbol"], overlap["path"]) == (
        "same_symbol",
        "pkg.Invoice",
        "",
    )
    assert (overlap["run_id"], overlap["namespace"], overlap["branch"]) == (
        first,
        "ns",
        "feat/split",
    )
    assert (overlap["agent"], overlap["summary"], overlap["hidden"]) == (
        "a",
        "split Invoice into two",
        False,
    )
    assert theirs["changed_on_trunk"] == [] and theirs["truncated"] is False


@pytest.mark.asyncio
async def test_a_completed_run_is_no_longer_an_overlap(team: Any) -> None:
    first = await _begun(team.a, "feat/one")
    second = await _begun(team.b, "feat/two")
    await team.a.run.intent(first, paths=["billing/models.py"], source="edited")
    seen = await team.b.run.intent(second, paths=["billing/models.py"], source="edited")
    assert [o["run_id"] for o in seen["overlaps"]] == [first]
    await team.a.run.complete(first, status="completed", final_response="done")
    after = await team.b.run.intent(second, paths=["billing/models.py"], source="edited")
    assert after["overlaps"] == []
    closed = await team.a.run.intent(first, paths=["billing/models.py"], source="edited")
    assert (closed["cause"], closed["recorded"]) == ("run_not_active", 0)


@pytest.mark.asyncio
async def test_the_header_names_the_run_a_call_leaves_out(team: Any) -> None:
    run_id = "cc-" + uuid.uuid4().hex
    await team.a.run.begin(goal="Split invoices", run_id=run_id, repo=REPO)
    body = {"org": team.org, "namespace": "ns", "paths": ["billing/api.py"]}
    auth = {"Authorization": f"Bearer {team.token}"}
    async with httpx.AsyncClient(base_url=team.url, timeout=30) as http:
        claimed = await http.post(
            "/v1/run.intent", json=body, headers={**auth, "X-Loom-Run-Id": run_id}
        )
        assert claimed.status_code == 200, claimed.text
        assert (claimed.json()["run_id"], claimed.json()["recorded"]) == (run_id, 1)
        unnamed = await http.post("/v1/run.intent", json=body, headers=auth)
        assert unnamed.status_code == 422, unnamed.text
        assert unnamed.json()["detail"]["code"] == "RUN_REQUIRED"
        absent = await http.post(
            "/v1/run.intent", json=body, headers={**auth, "X-Loom-Run-Id": "cc-absent"}
        )
        assert absent.status_code == 422 and absent.json()["detail"]["code"] == "RUN_REQUIRED"
    got = await team.a.run.get(run_id)
    assert [(i["path"], i["kind"], i["source"]) for i in got["intents"]] == [
        ("billing/api.py", "path", "edited")
    ]


@pytest.mark.asyncio
async def test_run_get_reads_back_every_key_and_a_lockfile_is_never_recorded(team: Any) -> None:
    run_id = await _begun(team.a, "feat/keys")
    out = await team.a.run.intent(
        run_id,
        paths=["/billing/models.py", "package-lock.json", "web/yarn.lock"],
        symbols=["pkg.Invoice.total"],
        summary="move totals",
        source="declared",
        subagent="agent-7",
    )
    assert (out["recorded"], out["cause"]) == (2, "repo_not_indexed")
    got = await team.a.run.get(run_id)
    keys = sorted((i["path"], i["symbol"], i["kind"], i["source"]) for i in got["intents"])
    assert keys == [
        ("", "pkg.Invoice.total", "symbol", "declared"),
        ("billing/models.py", "", "path", "declared"),
    ]
    for intent in got["intents"]:
        assert intent["first_seen"] and intent["first_seen"] <= intent["last_seen"]
    assert got["intents_expired"] is False


@pytest.mark.asyncio
async def test_an_edited_call_answers_no_trunk_changes(team: Any) -> None:
    run_id = await _begun(team.a, "feat/edit", base_commit="b" * 40)
    out = await team.a.run.intent(run_id, paths=["billing/models.py"], source="edited")
    assert out["changed_on_trunk"] == []


@pytest.mark.asyncio
async def test_another_namespaces_run_answers_as_missing(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    from loom import Agent
    from loom.errors import NotFound

    org = unique_org("run-intent-ns")
    token = mint_test_token(org=org, namespaces=["ns", "other"])
    async with (
        Agent(
            org=org, namespace="other", agent="a", base_url=control_plane_url, api_key=token
        ) as a,
        Agent(org=org, namespace="ns", agent="b", base_url=control_plane_url, api_key=token) as b,
    ):
        run_id = await _begun(a, "feat/x")
        with pytest.raises(NotFound):
            await b.run.intent(run_id, paths=["billing/models.py"])


# ---- the code index, in process -------------------------------------------------------

_MODELS = """def total(lines):
    return sum(lines)
"""
_API = """from billing.models import total


def create(lines):
    return total(lines)
"""
_DIFF = """--- a/billing/models.py
+++ b/billing/models.py
@@ -1,2 +1,2 @@ def total(lines):
 def total(lines):
-    return sum(lines)
+    return sum(lines, 0)
"""


@pytest.fixture
async def indexed(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A fresh org whose repository `REPO` is indexed in code namespace `code` (two files
    at one commit) with a PR ledger of two merges, and the registry answering for it."""
    from server.code.app.index.ingest import ingest_file
    from server.code.app.repo_scope import Repository
    from server.code.app.symbol import radius
    from server.code.domain.index.remote import repo_id_of
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings
    from server.tasks.app import repo_ref, run_intent

    org, code_ns, repo_id = unique_org("run-intent-code"), "code", repo_id_of(REPO)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    await get_client().connect()
    code = CodeRepo()
    commit = "c" * 40
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    # The model file again last, so each file's edges see the other's names.
    for path, source in (
        ("billing/models.py", _MODELS),
        ("billing/api.py", _API),
        ("billing/models.py", _MODELS),
    ):
        await ingest_file(
            code,
            org,
            code_ns,
            path=path,
            source=source.encode(),
            commit_sha=commit,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )
    await code.set_state(org, code_ns, "git_head", commit)
    base_merged = datetime.now(UTC).replace(microsecond=0, tzinfo=None) - timedelta(days=2)
    ch_client.insert(
        "loom.code_pr_history",
        [
            [org, code_ns, 700, "a" * 40, base_merged, ["billing/models.py"]],
            [org, code_ns, 812, "d" * 40, base_merged + timedelta(hours=1), ["billing/models.py"]],
        ],
        column_names=["org", "namespace", "pr_number", "merge_commit_sha", "merged_at", "files"],
    )

    # Whether the caller reads the code namespace; a case sets it false to read as a
    # principal who does not.
    found = SimpleNamespace(org=org, repo_id=repo_id, base="a" * 40, reads_code=True)

    async def readable(org_: str, ns: str) -> str:
        return code_ns if found.reads_code else ""

    async def no_groups(org_: str) -> tuple[Any, ...]:
        return ()

    registry = {repo_id: Repository(repo_id, "acme/billing", code_ns)}
    # The code-index reads of a cold process can outrun the hook path's deadlines; these
    # cases check what the reads answer, not how fast.
    monkeypatch.setattr(run_intent, "RADIUS_S", 10.0)
    monkeypatch.setattr(run_intent, "TRUNK_S", 10.0)
    monkeypatch.setattr(run_intent, "OPTIONAL_S", 20.0)
    monkeypatch.setattr(repo_ref, "repositories_by_id", lambda org_: registry)
    monkeypatch.setattr(repo_ref, "readable_repo_namespace", readable)
    monkeypatch.setattr(radius, "namespace_repo_tag", lambda org_, ns: f"repo:{repo_id}")
    monkeypatch.setattr(radius, "org_groups", no_groups)
    return found


async def _in_process_run(org: str, branch: str, base: str) -> str:
    from server.tasks.api.models_run import RunBeginInput
    from server.tasks.app.run import handle_run_begin

    begun = await handle_run_begin(
        RunBeginInput(
            org=org, namespace="ns", agent="a", goal="g", repo=REPO, branch=branch, base_commit=base
        )
    )
    return begun.run_id


async def _intent(org: str, run_id: str, **fields: Any) -> Any:
    from server.tasks.api.models_run import RunIntentInput
    from server.tasks.app.run_intent import handle_run_intent

    return await handle_run_intent(RunIntentInput(org=org, namespace="ns", run_id=run_id, **fields))


@pytest.mark.asyncio
async def test_a_diff_records_its_callers_and_both_sides_see_the_radius(indexed: Any) -> None:
    changer = await _in_process_run(indexed.org, "feat/total", indexed.base)
    caller = await _in_process_run(indexed.org, "feat/api", indexed.base)
    out = await _intent(indexed.org, changer, paths=["billing/models.py"], diff=_DIFF)
    assert out.cause == ""
    # The caller's file is about to be edited: it calls total, which the
    # other run changes.
    seen = await _intent(indexed.org, caller, paths=["billing/api.py"])
    radius = [(o.run_id, o.kind, o.direction, o.path) for o in seen.overlaps]
    assert (changer, "radius", "calls", "billing/api.py") in radius
    # And the changer, reporting again, hears that a file calling its symbol is edited.
    again = await _intent(indexed.org, changer, paths=["billing/models.py"], diff=_DIFF)
    called_by = [(o.run_id, o.kind, o.direction, o.their_paths) for o in again.overlaps]
    assert (caller, "radius", "called_by", ["billing/api.py"]) in called_by


@pytest.mark.asyncio
async def test_a_declared_call_lists_the_files_changed_on_trunk_since_the_base(
    indexed: Any,
) -> None:
    run_id = await _in_process_run(indexed.org, "feat/plan", indexed.base)
    declared = await _intent(
        indexed.org, run_id, paths=["billing/models.py", "billing/api.py"], source="declared"
    )
    assert [(c.path, c.pr_number) for c in declared.changed_on_trunk] == [
        ("billing/models.py", 812)
    ]
    edited = await _intent(indexed.org, run_id, paths=["billing/models.py"], source="edited")
    assert edited.changed_on_trunk == []


@pytest.mark.asyncio
async def test_run_get_lists_the_code_index_rows_only_to_a_reader_of_that_index(
    indexed: Any,
) -> None:
    """A writer who reads the code index records a diff: its symbol at its file and the
    file that calls it. A viewer of the namespace who cannot read the repository's code
    namespace reads the run with its file and neither of them, as run.intent answers
    neither: any of them would show that the repository is indexed."""
    from server.tasks.api.models_run import RunGetInput
    from server.tasks.app.run import handle_run_get

    run_id = await _in_process_run(indexed.org, "feat/total", indexed.base)
    out = await _intent(indexed.org, run_id, paths=["billing/models.py"], diff=_DIFF)
    assert out.cause == ""
    read = RunGetInput(org=indexed.org, namespace="ns", run_id=run_id)
    listed = {(i.repo_id, i.kind, i.path) for i in (await handle_run_get(read)).intents}
    assert {
        (indexed.repo_id, "path", "billing/models.py"),
        (indexed.repo_id, "symbol", "billing/models.py"),
        (indexed.repo_id, "radius", "billing/api.py"),
    } <= listed, listed
    indexed.reads_code = False
    hidden = (await handle_run_get(read)).intents
    assert [(i.repo_id, i.kind, i.path, i.symbol) for i in hidden] == [
        (indexed.repo_id, "path", "billing/models.py", "")
    ]
