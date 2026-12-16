"""`code.rename_plan` over a real index: the Python fixture under `tests/fixtures/rename/py/`
and the TypeScript one under `tests/fixtures/rename/ts/`, each committed to a git
repository, ingested file by file into the live ClickHouse, and planned through the
handler with the repository as the namespace's mirror. The diff applies, the fixture's own
tests pass on the renamed tree and fail on a textual replace; the sites the plan cannot
bind, local edits, refusals, paging, a stale file and another namespace's symbol id answer
as the op promises. Skips without LOOM_CH_HOST; the TypeScript case skips without a `node`
that strips types."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "rename" / "py"
TS_FIXTURE = FIXTURE.parent / "ts"


def _git(work: Path, *args: str, stdin: bytes | None = None) -> str:
    done = subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        input=stdin,
        capture_output=True,
    )
    assert done.returncode == 0, done.stderr.decode()
    return done.stdout.decode().strip()


def _commit(work: Path, files: dict[str, bytes]) -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    return _git(work, "rev-parse", "HEAD")


async def _ingest(w: Any, ns: str, sha: str, paths: list[str]) -> None:
    """Every path of `paths` at `sha` into `ns`, symbols first and edges second, as a
    full build leaves them; then the head."""
    from server.code.app.index import gitrepo
    from server.code.app.index.ingest import ingest_file

    for edges_only in (False, True):
        for path in sorted(paths):
            await ingest_file(
                w.repo,
                w.org,
                ns,
                path=path,
                source=await gitrepo.show_file(str(w.work / ".git"), sha, path),
                commit_sha=sha,
                embedding_model=w.embedder.model_name,
                embedder=w.embedder,
                edges_only=edges_only,
            )
    await w.repo.set_state(w.org, ns, "git_head", sha)


@pytest.fixture
async def world(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Any:
    """The fixture `request.param` names, the Python one by default, indexed at its head."""
    from server.code.store.index import CodeRepo
    from server.core.background import drain_task_sets
    from server.core.ch import get_client
    from server.embedding import embedder as embedder_mod
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    client = get_client()
    await client.connect()
    fake = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr(embedder_mod, "get_embedder", lambda: fake)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    work = tmp_path / "work"
    shutil.copytree(getattr(request, "param", FIXTURE), work)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "fixture")
    head = _git(work, "rev-parse", "HEAD")
    org = unique_org("rename")
    ns, other = "renames", "other-renames"
    entries = [
        # one repository behind both: entries on one clone name one remote
        {"org": org, "namespace": n, "repo": "example/renames", "git_dir": str(work / ".git")}
        for n in (ns, other)
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    w = SimpleNamespace(
        repo=CodeRepo(), work=work, org=org, ns=ns, other=other, head=head, embedder=fake
    )
    await _ingest(w, ns, head, _git(work, "ls-files").split("\n"))
    try:
        yield w
    finally:
        assert await drain_task_sets(timeout_s=10)
        await client.disconnect()


async def _plan(w: Any, **kwargs: Any) -> Any:
    from server.code.api.models_rename import CodeRenamePlanInput
    from server.code.app.rename.handler import handle_code_rename_plan

    body = {"org": w.org, "namespace": w.ns, "new_name": "Account", **kwargs}
    return await handle_code_rename_plan(CodeRenamePlanInput(**body))


def _apply(work: Path, diff: str, *, cwd: str = "", check: bool = False) -> None:
    from server.code.domain.rename.patch import APPLY_LINE

    line = APPLY_LINE.replace("apply --3way", "apply --check") if check else APPLY_LINE
    done = subprocess.run(
        ["sh", "-c", line], cwd=work / cwd, input=diff.encode(), capture_output=True
    )
    assert done.returncode == 0, done.stderr.decode()


def _node_test(work: Path) -> int:
    """The TypeScript fixture's tests, run by Node with its types stripped."""
    return subprocess.run(
        ["node", "--test", "src/use.test.ts"], cwd=work, capture_output=True
    ).returncode


def _node_strips_types() -> str:
    """Why the TypeScript fixture's tests cannot run here, or ''."""
    if shutil.which("node") is None:
        return "node is not installed"
    done = subprocess.run(
        ["node", "-p", "Boolean(process.features.typescript)"], capture_output=True
    )
    if done.stdout.decode().strip() != "true":
        return "this node does not strip TypeScript types (Node 22.18 or later does)"
    return ""


def _pytest(work: Path) -> int:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
        cwd=work,
        capture_output=True,
    ).returncode


async def test_a_python_rename_applies_and_the_fixture_tests_pass(
    world: Any, tmp_path: Path
) -> None:
    w = world
    out = await _plan(w, name="Foo")
    assert out.verdict == "review_unresolved", (out.causes, out.unresolved)
    assert out.as_of == w.head and out.target is not None and out.target.scope == "module"
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ('app/use.py:22:return getattr(pm, "Foo")  # noqa: B009', "name_in_string")
    ]
    removed = [
        line[1:]
        for line in out.diff.splitlines()
        if line.startswith("-") and not line.startswith("---")
    ]
    added = [
        line[1:]
        for line in out.diff.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    assert len(removed) == len(added)
    for old, new in zip(removed, added, strict=True):
        assert re.sub(r"\bFoo\b", "Account", old) == new, (old, new)  # only Foo tokens
    assert 'TITLE = "Foo"' not in removed and not any("AccountBar" in a for a in added), out.diff
    stripped = {line.strip() for line in added}
    assert {"class FooBar(Account):", 'with patch("pkg.models.Account") as fake:'} <= stripped
    _apply(w.work, out.diff, cwd="app")
    assert _pytest(w.work) == 0
    # A textual replace renames what is text too, and the fixture's tests see it.
    sed = tmp_path / "sed"
    shutil.copytree(FIXTURE, sed)
    for path in sed.rglob("*.py"):
        path.write_text(path.read_text().replace("Foo", "Account"))
    assert _pytest(sed) != 0


@pytest.mark.parametrize("world", [TS_FIXTURE], indirect=True)
async def test_a_typescript_rename_applies_and_the_fixture_tests_pass(
    world: Any, tmp_path: Path
) -> None:
    if why := _node_strips_types():
        pytest.skip(why)
    w = world
    out = await _plan(w, name="Foo")
    # scope rules bind a TypeScript plan, no type checker, so it is never complete; and
    # what `wrap()` returns may be a module, whose member the agent decides
    assert out.verdict == "review_unresolved", (out.causes, out.unresolved)
    assert out.causes == ["scope_only", "unbound_import", "mentions_unlisted"], out.causes
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("src/use.test.ts:15:assert.equal(wrap().Foo, Foo);", "unbound_import")
    ]
    assert out.target is not None and out.target.scope == "module"
    assert sorted(f.path for f in out.files) == ["src/models.ts", "src/use.test.ts", "src/use.ts"]
    added = {
        line[1:].strip()
        for line in out.diff.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    }
    # the barrel's import, the namespace member, the object key and the base
    assert {
        'import { Account } from "./index.ts";',
        "return new m.Account(size);",
        "return { Foo: Account };",
        "export class FooBar extends Account {}",
    } <= added, out.diff
    assert "export function foo(): Account {" in added, out.diff  # `foo` is another name
    assert not any("AccountBar" in a for a in added), out.diff
    _apply(w.work, out.diff, cwd="src")
    assert _node_test(w.work) == 0
    # A textual replace renames what is text too, and the fixture's tests see it.
    sed = tmp_path / "sed"
    shutil.copytree(TS_FIXTURE, sed)
    for path in sed.rglob("*.ts"):
        path.write_text(path.read_text().replace("Foo", "Account"))
    assert _node_test(sed) != 0


async def test_a_call_through_an_untyped_parameter_is_left_to_the_agent(world: Any) -> None:
    out = await _plan(world, name="pkg/models.py:5", new_name="store")
    assert out.target is not None and out.target.scope == "member"
    sites = {(u.site.split(":")[0] + ":" + u.site.split(":")[1], u.cause) for u in out.unresolved}
    assert ("pkg/models.py:21", "dynamic_dispatch") in sites
    assert "+        return self.store()" in out.diff and "x.store()" not in out.diff


async def test_changed_paths_are_never_edited(world: Any) -> None:
    out = await _plan(world, name="Foo", changed_paths=["app/use.py"])
    assert out.verdict == "review_unresolved"
    assert "app/use.py" not in [f.path for f in out.files] and "a/app/use.py" not in out.diff
    use = {u.cause for u in out.unresolved if u.site.startswith("app/use.py:")}
    assert use == {"changed_since_index", "name_in_string"}  # a lookup by name stays one


async def test_refusals(world: Any) -> None:
    shadowed = await _plan(world, name="Foo", new_name="FooBar")
    assert shadowed.verdict == "shadowing" and shadowed.diff == ""
    assert {u.cause for u in shadowed.unresolved} == {"shadowing"}
    ambiguous = await _plan(world, name="save", new_name="store")
    assert ambiguous.verdict == "ambiguous" and len(ambiguous.candidates) == 2
    invalid = await _plan(world, name="Foo", new_name="class")
    assert invalid.verdict == "invalid_identifier" and invalid.causes == ["reserved_word"]


async def test_a_file_that_star_imports_a_barrel_of_the_target_is_read_for_shadowing(
    world: Any,
) -> None:
    """app/star.py never names Foo, so the old name's search does not find it; its star
    import of pkg, which star-imports pkg.models, would hand the class to its `len`."""
    w = world
    star = b"from pkg import *  # noqa: F403\n\n\ndef count(items):\n    return len(items)\n"
    head = _commit(w.work, {"app/star.py": star})
    await _ingest(w, w.ns, head, ["app/star.py"])
    out = await _plan(w, name="Foo", new_name="len")
    assert out.verdict == "shadowing", (out.causes, out.unresolved)
    assert [(u.site, u.cause) for u in out.unresolved] == [
        ("app/star.py:5:return len(items)", "shadowing")
    ]


async def test_a_rename_over_the_file_cap_is_capped(world: Any) -> None:
    w = world
    many = {f"gen/m{i:03}.py": b"from pkg.models import Foo\n\nx = Foo(1)\n" for i in range(201)}
    head = _commit(w.work, many)
    await _ingest(w, w.ns, head, list(many))
    out = await _plan(w, name="Foo")
    assert out.verdict == "capped" and "files_capped" in out.causes
    assert out.diff == "" and out.files == [] and out.edits_count > 400


async def test_pages_apply_alone_and_join_to_the_whole_plan(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.rename import reply

    monkeypatch.setattr(reply.patch, "PAGE_TOKENS", 300)
    monkeypatch.setattr(reply.patch, "FIRST_PAGE_MIN_TOKENS", 300)
    w = world
    whole = await _plan(w, name="Foo", format="patch")
    pages = [await _plan(w, name="Foo")]
    while pages[-1].next_offset is not None:
        pages.append(await _plan(w, name="Foo", offset=pages[-1].next_offset))
    assert len(pages) > 1 and {p.plan_id for p in pages} == {whole.plan_id}
    paths = [f.path for p in pages for f in p.files]
    assert paths == [f.path for f in whole.files] and len(set(paths)) == len(paths)
    assert "".join(p.diff for p in pages) == whole.diff
    for p in pages:
        _apply(w.work, p.diff, check=True)
    assert pages[1].unresolved == [] and pages[1].mentions == []

    async def routes() -> list[tuple[str, ...]]:
        from server.core.ch import get_client

        found = await get_client().client.query(
            "SELECT route FROM loom.code_search_trace WHERE org = {org:String}"
            " AND namespace = {ns:String} AND trace_run_id = {id:String}",
            parameters={"org": w.org, "ns": w.ns, "id": pages[1].trace_run_id},
        )
        return list(found.result_rows)

    assert await eventually(routes, description="page 2's trace") == [("rename_plan_cached",)]


async def test_a_file_the_index_has_not_read_at_the_head_is_index_stale(world: Any) -> None:
    w = world
    use = (w.work / "app/use.py").read_bytes() + b"\n\ndef again():\n    return Foo(6)\n"
    head = _commit(w.work, {"app/use.py": use})
    await w.repo.set_state(w.org, w.ns, "git_head", head)
    out = await _plan(w, name="Foo")
    stale = {u.cause for u in out.unresolved if u.site.startswith("app/use.py:")}
    assert stale == {"index_stale_file", "name_in_string"}
    assert "app/use.py" not in [f.path for f in out.files]


async def test_another_namespaces_symbol_id_is_not_found(world: Any) -> None:
    from server.core.errors import NotFoundError

    w = world
    await _ingest(w, w.other, w.head, ["pkg/other.py"])
    mine = await _plan(w, name="Foo")
    assert mine.target is not None
    with pytest.raises(NotFoundError) as foreign:
        await _plan(w, namespace=w.other, symbol_id=mine.target.symbol_id)
    with pytest.raises(NotFoundError) as missing:
        await _plan(w, namespace=w.other, symbol_id="0" * len(mine.target.symbol_id))
    assert str(foreign.value).replace(mine.target.symbol_id, "<id>") == str(missing.value).replace(
        "0" * len(mine.target.symbol_id), "<id>"
    )
    with pytest.raises(NotFoundError):
        await _plan(w, namespace=w.other, name="Foo")
