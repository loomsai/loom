"""`loom docs check` against Loom in process, on a repository indexed here: the SDK's
transport hands each call to the op's handler on the test's event loop, as a writer of
the documents' namespace and the repository.

A checkout's changed Markdown is checked against the trunk index and stores nothing: a
broken anchor counts, a link to a file the branch adds and a glob matching files it adds
do not, a mistyped glob does, and 120 files go in batches of 50. The stored check counts
the link and anchor codes until their fixes, never a near duplicate unless `--codes`
names it, drops a gone source once the page is rebuilt, and `--repo` prints the
repository's check state, flag precision and confirm shares."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration.test_document_check import DEPLOY  # noqa: E402
from tests.integration.test_living_documents_reads import (  # noqa: E402
    ORG,
    STALE,
    _Repo,
    as_writer,
)
from tests.integration.test_living_documents_reads import repo as repo  # noqa: E402

pytestmark = pytest.mark.asyncio

Run = Callable[..., Awaitable[tuple[int, str, str]]]


class _Calls:
    """The ops the CLI called, in order."""

    def __init__(self) -> None:
        self.ops: list[str] = []
        self.bodies: list[dict[str, Any]] = []

    def of(self, op: str) -> list[dict[str, Any]]:
        return [b for o, b in zip(self.ops, self.bodies, strict=True) if o == op]


async def _dispatch(op: str, body: dict[str, Any], namespaces: tuple[str, ...]) -> Any:
    """The op's handler on `body` as the transport calls it: the fields the op takes, as a
    writer of `namespaces`; (status, answer)."""
    from fastapi import HTTPException

    from server.operations.registry import OPERATIONS_BY_NAME

    spec = OPERATIONS_BY_NAME[op]
    fields = {k: v for k, v in body.items() if k in spec.input_model.model_fields}
    with as_writer(*namespaces):
        try:
            out = await spec.handler(spec.input_model.model_validate(fields))
        except HTTPException as e:
            return e.status_code, {"detail": e.detail}
    return 200, out.model_dump(mode="json")


@pytest.fixture
async def calls() -> _Calls:
    return _Calls()


@pytest.fixture
async def loom(
    repo: _Repo,
    calls: _Calls,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> Run:
    """Runs `loom docs check <argv>` from `cwd` in a thread, its calls answered on this
    loop; its exit code, standard output and standard error."""
    from loom import cli

    loop = asyncio.get_running_loop()
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://loom.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "in-process")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    namespaces = (repo.ns, repo.trunk)

    def answer(request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        calls.ops.append(op)
        calls.bodies.append(body)
        done = asyncio.run_coroutine_threadsafe(_dispatch(op, body, namespaces), loop)
        status, payload = done.result(timeout=300)
        return httpx.Response(status, json=payload)

    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(answer)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)

    async def run(*argv: str, cwd: Path | None = None) -> tuple[int, str, str]:
        monkeypatch.chdir(cwd or tmp_path)
        capsys.readouterr()
        code = await asyncio.to_thread(cli.main, ["docs", "check", *argv, "--org", ORG], "loom")
        printed = capsys.readouterr()
        return code, printed.out, printed.err

    return run


class _Checkout:
    """A clone of the indexed repository whose `origin` is the repository's remote, on a
    branch off its trunk."""

    def __init__(self, env: _Repo, root: Path) -> None:
        self.root = root
        self._env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        subprocess.run(
            ["git", "clone", "-q", str(env.repo.root), str(root)],
            check=True,
            capture_output=True,
            env=self._env,
        )
        tag = env.trunk.removeprefix("code-widgets-")
        self.git("remote", "set-url", "origin", f"https://github.com/acme/widgets-{tag}.git")
        self.git("checkout", "-q", "-b", "feature")

    def git(self, *args: str) -> str:
        argv = ["git", "-c", "user.name=it", "-c", "user.email=it@example.com", *args]
        done = subprocess.run(
            argv, cwd=self.root, env=self._env, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, files: dict[str, str]) -> None:
        for path, text in files.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text)
            self.git("add", path)
        self.git("commit", "-q", "-m", "branch")


@pytest.fixture
def checkout(repo: _Repo, tmp_path: Path) -> _Checkout:
    return _Checkout(repo, tmp_path / "checkout")


def _stored(ch_client: Any) -> tuple[int, int]:
    """The org's document and parse-record rows."""
    counts = []
    for table in ("documents", "document_parses"):
        found = ch_client.query(
            f"SELECT count() FROM loom.{table} WHERE org = {{org:String}}",
            parameters={"org": ORG},
        )
        counts.append(found.result_rows[0][0])
    return counts[0], counts[1]


_BROKEN = (
    "# Guide\n\n## Charge\n\n<!-- loom:covers src/billing.py#charge -->\n\nCharge a card.\n\n"
    "## Void\n\n<!-- loom:covers src/billing.py#void -->\n\nVoid a charge.\n"
)


async def test_changed_reports_a_broken_anchor_exits_1_and_stores_nothing(
    repo: _Repo, loom: Run, checkout: _Checkout, calls: _Calls, ch_client: Any
) -> None:
    """A branch's guide citing a function the trunk never had exits 1 and names it; the
    function it does have reads fresh. Nothing is stored: no document and no parse
    record."""
    checkout.commit({"docs/guide.md": _BROKEN})
    before = _stored(ch_client)
    code, out, err = await loom("--changed", "origin/main", cwd=checkout.root)
    assert code == 1, (out, err)
    lines = out.splitlines()
    assert lines[0] == (
        f"{repo.trunk}: 1 Markdown files of this checkout, against the code indexed at"
        f" {repo.head[:12]}"
    )
    assert lines[1:] == [
        "docs/guide.md  (the repository's document paths do not select it: it is not a document)",
        "  docs/guide.md › Charge  `src/billing.py#charge` (inline symbol): fresh",
        "  anchor_broken  docs/guide.md › Void  `src/billing.py#void` (inline symbol): unresolved"
        " — no definition by that name  counts",
        "findings that count: anchor_broken",
    ]
    (sent,) = calls.of("knowledge.inspect")
    assert [t["repo_path"] for t in sent["check_texts"]] == ["docs/guide.md"]
    assert _stored(ch_client) == before


async def test_a_link_to_a_file_the_branch_adds_is_not_broken(
    loom: Run, checkout: _Checkout
) -> None:
    """A relative link to a Markdown file the branch adds exists once it merges: it is
    not printed and the check exits 0; a link to a file nobody holds counts."""
    checkout.commit(
        {
            "docs/guide.md": "# Guide\n\nSee [setup](setup.md).\n",
            "docs/setup.md": "# Setup\n\nInstall it.\n",
        }
    )
    code, out, err = await loom("--changed", "origin/main", cwd=checkout.root)
    assert code == 0, (out, err)
    assert "setup.md`" not in out and out.splitlines()[-1] == "no finding counts"

    checkout.commit({"docs/guide.md": "# Guide\n\nSee [setup](setup.md) and [gone](gone.md).\n"})
    code, out, _ = await loom("--changed", "origin/main", cwd=checkout.root)
    assert code == 1
    assert (
        "  document_link_broken  docs/guide.md:3 › Guide  link to `gone.md`: no Loom document"
        " there  counts"
    ) in out.splitlines()
    assert "`setup.md`" not in out


async def test_a_glob_matching_new_files_resolves_after_merge_and_exits_0(
    loom: Run, checkout: _Checkout
) -> None:
    """A glob that matches nothing at the indexed head but matches a file the branch adds
    resolves after merge: printed so, not counted."""
    checkout.commit(
        {
            "docs/jobs.md": "---\npaths: [src/jobs/*.py]\n---\n# Jobs\n\nThe nightly jobs.\n",
            "src/jobs/nightly.py": "def run():\n    return 0\n",
        }
    )
    code, out, err = await loom("--changed", "origin/main", cwd=checkout.root)
    assert code == 0, (out, err)
    assert any(
        line.startswith("  anchor_broken  docs/jobs.md  `src/jobs/*.py`")
        and line.endswith("; resolves after merge")
        for line in out.splitlines()
    ), out


async def test_a_mistyped_glob_still_exits_1(loom: Run, checkout: _Checkout) -> None:
    """A glob that matches nothing at the head nor in the checkout counts."""
    checkout.commit(
        {
            "docs/jobs.md": "---\npaths: [src/job/*.py]\n---\n# Jobs\n\nThe nightly jobs.\n",
            "src/jobs/nightly.py": "def run():\n    return 0\n",
        }
    )
    code, out, _ = await loom("--changed", "origin/main", cwd=checkout.root)
    assert code == 1
    assert any(
        line.startswith("  anchor_broken  docs/jobs.md  `src/job/*.py`") and line.endswith("counts")
        for line in out.splitlines()
    ), out


async def test_120_files_are_checked_in_batches_and_exit_on_findings(
    loom: Run, checkout: _Checkout, calls: _Calls
) -> None:
    """120 changed files go in three calls of at most 50; one broken link among them
    exits 1 and is named under its file."""
    files = {
        f"docs/page-{n:03d}.md": f"# Page {n}\n\n<!-- loom:covers src/billing.py#refund -->\n\n"
        "Refund a card.\n"
        for n in range(120)
    }
    files["docs/page-117.md"] += "\nSee [nothing](nothing.md).\n"
    checkout.commit(files)
    code, out, err = await loom("--changed", "origin/main", cwd=checkout.root)
    assert code == 1, (out, err)
    sent = calls.of("knowledge.inspect")
    assert [len(b["check_texts"]) for b in sent] == [50, 50, 20]
    assert [t["repo_path"] for b in sent for t in b["check_texts"]] == sorted(files)
    assert ": 120 Markdown files of this checkout" in out.splitlines()[0]
    assert "  document_link_broken  docs/page-117.md:7 › Page 117  link to `nothing.md`" in out
    assert out.splitlines()[-1] == "findings that count: document_link_broken"


async def test_codes_exit_1_before_and_0_after_the_fixes(repo: _Repo, loom: Run) -> None:
    """An anchor declared with no repository to resolve it in and a link to a page that
    does not exist count; the declaration given a repository and the page written, the
    same check exits 0."""
    unscoped = f"doc://unscoped-{repo.rid}.md"
    await repo.write(unscoped, STALE, tags=[])
    await repo.write("guide/intro.md", "# Intro\n\nSee [setup](setup.md).\n")
    code, out, err = await loom("--namespace", repo.ns)
    assert code == 1, (out, err)
    assert out.splitlines()[0] == f"{repo.ns}: document checks"
    assert "anchor_invalid  warning  documents: 1  counts" in out
    assert "document_link_broken  warning  documents: 1  counts" in out
    assert out.splitlines()[-1] == "findings that count: anchor_invalid, document_link_broken"

    await repo.write(unscoped, STALE)
    await repo.write("guide/setup.md", "# Setup\n\nInstall it.\n")
    code, out, err = await loom("--namespace", repo.ns)
    assert code == 0, (out, err)
    assert out.splitlines()[-1] == "no finding counts"


async def test_a_near_duplicate_alone_exits_0_without_codes(repo: _Repo, loom: Run) -> None:
    """A section repeated in two documents is printed and not counted by default; named in
    `--codes`, it counts."""
    await repo.write("guide/deploy.md", f"# Deploy\n\n## Rollout\n\n{DEPLOY}\n")
    await repo.write("guide/ops.md", f"# Ops\n\n## Rollout\n\n{DEPLOY}\n")
    code, out, err = await loom("--namespace", repo.ns)
    assert code == 0, (out, err)
    assert "near_duplicate_sections  warning  documents: 2  not counted (--codes)" in out
    assert "guide/deploy.md › Rollout" in out and "guide/ops.md › Rollout" in out
    code, out, _ = await loom("--namespace", repo.ns, "--codes", "near_duplicate_sections")
    assert code == 1
    assert out.splitlines()[-1] == "findings that count: near_duplicate_sections"


async def test_namespace_exits_0_after_a_rebuild_drops_a_gone_source(
    repo: _Repo, loom: Run
) -> None:
    """A page built from a deleted document counts derived_from_gone; rebuilt without it,
    the check exits 0."""
    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput
    from server.knowledge.app.writes import handle_knowledge_delete

    await repo.write("kb/source.md", "# Source\n\nRates are fixed.\n")
    page = "# Page\n\nRates are fixed.\n"
    await repo.write(
        "kb/page.md", page, derived_from=[{"source_uri": "kb/source.md", "revision": 1}]
    )
    with as_writer(repo.ns, repo.trunk):
        await handle_knowledge_delete(
            KnowledgeDeleteInput(org=ORG, namespace=repo.ns, source_uri="kb/source.md")
        )
    code, out, err = await loom("--namespace", repo.ns)
    assert code == 1, (out, err)
    assert "  kb/page.md  a source it was built from was deleted" in out.splitlines()
    await repo.write("kb/page.md", page, derived_from=[])
    code, out, err = await loom("--namespace", repo.ns)
    assert code == 0, (out, err)


async def test_repo_prints_check_state_precision_and_confirm_shares(
    repo: _Repo, loom: Run, ch_client: Any
) -> None:
    """`--repo` checks the repository's trunk namespace and prints its check state, its
    flag precision by channel and change kind, and its confirms: twelve closes of body
    changes in the window, ten by a person's confirm."""
    from server.core.datetimes import naive_utc_now
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    with as_writer(repo.ns, repo.trunk):
        await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=ORG,
                namespace=repo.trunk,
                source_uri=f"doc://billing-{repo.rid}.md",
                content=STALE,
                tags=[f"repo:{repo.rid}"],
            )
        )
    await repo.follow()
    at = naive_utc_now() - timedelta(days=1)
    for k in range(12):
        how, closer = ("confirmed", "person") if k < 10 else ("text_changed", "agent")
        ch_client.command(
            "INSERT INTO loom.document_mark_events (org, repo_id, day, namespace, source_uri,"
            " mark_id, at, cause, event, opened_at, channel, state, change_kind, how, closer)"
            " VALUES ({org:String}, {rid:String}, toDate({at:DateTime64(3)}), {ns:String},"
            " 'doc://x.md', {mark:UUID}, {at:DateTime64(3)}, 'code', 'part_closed',"
            " {at:DateTime64(3)}, 'inline', 'changed', 'body', {how:String}, {closer:String})",
            parameters={
                "org": ORG,
                "rid": repo.rid,
                "at": at,
                "ns": repo.trunk,
                "mark": str(uuid.uuid4()),
                "how": how,
                "closer": closer,
            },
        )
    code, out, err = await loom("--repo", repo.trunk)
    assert code == 0, (out, err)
    lines = out.splitlines()
    assert lines[0] == f"{repo.trunk}: document checks"
    assert "anchor_precision_low  warning  repositories: 1  not counted (--codes)" in lines
    checked = f"Loom has checked {repo.trunk} up to {repo.head[:12]} (level with the index); "
    at = next(n for n, line in enumerate(lines) if line.startswith(checked))
    assert lines[at + 1 : at + 3] == [
        "  precision over 30 days: inline 17% (12) · body 17% (12)",
        "  confirms: 10, by agents or unattended 0% · open longer than 30 days: 0",
    ]
