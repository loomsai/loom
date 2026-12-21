"""`loom pr decisions` (the Python SDK's command): how it finds the repository and the PR
with gh, what it sends to `decision.pr_block`, the line and exit code of each state of
the answer in a dry run and with `--apply`, the write through gh, and the offer state it
keeps.

The server is an `httpx.MockTransport` that answers `ops.capabilities` and each
`decision.pr_block` call; gh is a stand-in for `subprocess.run` that answers by its first
two words and records each call, while git runs for real in a checkout the test makes."""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_pr_decisions, pr_offer_state
from loom.cli_person import AGENT_MARKERS
from loom.pr_lines import PR_LINES

from server.cli.login import SDK_COMMANDS
from tests.unit.docs_cli import USER_INFO_MARKS
from tests.unit.git_repo import git
from tests.unit.test_cli_curator import _wired

OP = "decision.pr_block"
REPO = "github.com/acme/shop"
SERVER = "http://example.invalid"
RUN = "cc-5d1c2e9a"
HASH = "9c1e04b7aa21"
D1 = {
    "key": "decision:3f9a0c2e7b1d4a55",
    "namespace": "code-shop",
    "stage": "decided",
    "line": "Retry failed upload parts with backoff.",
}
D2 = {
    "key": "decision:a17c0e44b2d9f310",
    "namespace": "coding",
    "stage": "proposed",
    "line": "Keep part size at 8 MiB.",
}
D3 = {
    "key": "decision:0b6f4a8c2d17e9a1",
    "namespace": "coding",
    "stage": "decided",
    "line": "Cap retries at 60 s.",
}
BLOCK = (
    f"<!-- loom:decisions-start v1 keys={D1['key']},{D2['key']} sha256={HASH} -->\n"
    "### Decisions behind this change\n\n"
    "Recorded with ClickHouse Loom: run cc-5d1c2e9a.\n"
    f"<!-- loom:decisions-end\nLoom-Run: {RUN}\n-->"
)
PREVIEW = f"Decisions behind this change\nDecision: {D1['line']}\n\nDecision: {D2['line']}"
# A description as GitHub keeps one typed in the browser: CRLF line ends.
BODY = "Retry uploads.\r\n\r\nFixes #12.\r\n"
VIEW = {
    "number": 42,
    "body": BODY,
    "url": f"https://{REPO}/pull/42",
    "headRefName": "feat/x",
    "files": [{"path": "src/upload.py"}],
    "changedFiles": 1,
}
# The branch's open PR as `gh pr list` answers it: pushed from the origin's owner.
LISTED = {**VIEW, "headRepositoryOwner": {"id": "MDQ6VXNlcjE=", "login": "acme"}}
_REAL_RUN = subprocess.run
_REAL_CLIENT = httpx.AsyncClient


def _answer(**over: Any) -> dict[str, Any]:
    """A `decision.pr_block` answer: D1 and D2 of one linked run, already current in the
    description; `over` replaces fields."""
    return {
        "block": BLOCK,
        "hash": HASH,
        "offer_hash": HASH,
        "preview": PREVIEW,
        "body": BODY,
        "changed": False,
        "body_chars": len(BODY),
        "decisions": [D1, D2],
        "added": [],
        "removed": [],
        "more": 0,
        "elsewhere": {"count": 0, "prs": []},
        "withheld": {"private": 0, "sensitive": 0, "private_keys": []},
        "not_current": {"superseded": 0, "retired": 0, "expired": 0},
        "redacted": 0,
        "runs": [RUN],
        "runs_from": ["linked"],
        "edited": False,
        "forge": "github",
        "degraded": [],
        "ignored_args": [],
        **over,
    }


def _added(**over: Any) -> dict[str, Any]:
    """The answer for a description with no block: D1 and D2 added after it."""
    spliced = f"{BODY}\n{BLOCK}"
    return _answer(**{"body": spliced, "changed": True, "added": [D1, D2], **over})


class _Server:
    """Serves `ops` and answers each `decision.pr_block` call with `reply` (an answer, a
    `(status, body)` pair, or a function of the request body giving either), keeping the
    bodies."""

    def __init__(self, reply: Any, ops: tuple[str, ...] = (OP,)) -> None:
        self.reply, self.ops = reply, ops
        self.sent: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ops.capabilities":
            return httpx.Response(200, json={"ops": [{"name": op} for op in self.ops]})
        assert request.url.path == f"/v1/{OP}"
        body = json.loads(request.content)
        self.sent.append(body)
        reply = self.reply(body) if callable(self.reply) else self.reply
        status, answer = reply if isinstance(reply, tuple) else (200, reply)
        return httpx.Response(status, json=answer)


_Reply = tuple[int, str] | tuple[int, str, str] | BaseException


class _Gh:
    """`subprocess.run` with gh answered from `replies`, keyed by its first two words
    (`pr view`): each `(code, stdout[, stderr])`, an exception to raise, or a function of
    the arguments giving one. Every call of gh is recorded with its timeout, which is
    GH_TIMEOUT_S but for the paged `gh api` read; any other program runs."""

    def __init__(
        self, replies: dict[str, _Reply | Callable[[list[str]], _Reply]] | None = None
    ) -> None:
        self.replies: dict[str, Any] = {
            "auth status": (0, ""),
            "repo set-default": (0, "acme/shop\n"),
            "pr view": (0, json.dumps(VIEW)),
            "pr list": (0, json.dumps([LISTED])),
            "pr edit": (0, ""),
            **(replies or {}),
        }
        self.calls: list[list[str]] = []
        self.timeouts: dict[str, float] = {}

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[0] != "gh":
            return _REAL_RUN(argv, **kwargs)
        words = " ".join(argv[1:3])
        if words != "api --paginate":
            assert kwargs["timeout"] == cli_pr_decisions.GH_TIMEOUT_S
        self.calls.append(argv[1:])
        self.timeouts[words] = kwargs["timeout"]
        reply = self.replies[words]
        if callable(reply):
            reply = reply(argv[1:])
        if isinstance(reply, BaseException):
            raise reply
        code, out, *err = reply
        return subprocess.CompletedProcess(argv, code, out, err[0] if err else "")

    def named(self, words: str) -> list[list[str]]:
        """The recorded calls that start with `words`."""
        return [c for c in self.calls if " ".join(c).startswith(words)]


@pytest.fixture(autouse=True)
def piped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """No agent's shell around the command, its output captured, and the offer state in
    the test's own folder: the state file's path."""
    for name in (*AGENT_MARKERS, "LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    state = tmp_path / "home" / ".loom" / "pr-decisions.json"
    monkeypatch.setattr(pr_offer_state, "STATE_PATH", state)
    return state


@pytest.fixture
def outside(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A working directory that is no checkout."""
    work = tmp_path / "plain"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return work


def _checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, branch: str, origin: str) -> Path:
    # a host's `remote.pushDefault` would name the remote of a branch that sets none
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    work = tmp_path / "work"
    git(tmp_path, "init", "-b", branch, str(work))
    (work / "a.py").write_text("one\n")
    git(work, "add", ".")
    git(work, "commit", "-m", "first")
    git(work, "remote", "add", "origin", origin)
    monkeypatch.chdir(work)
    return work


@pytest.fixture
def checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A checkout of acme/shop on branch feat/x: its root."""
    return _checkout(monkeypatch, tmp_path, "feat/x", "https://github.com/acme/shop.git")


def _wire(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server: _Server, gh: _Gh | None = None
) -> tuple[_Server, _Gh]:
    """`server` and `gh` in place of the earlier ones a test wired."""
    gh = gh or _Gh()
    monkeypatch.setattr(cli_pr_decisions.subprocess, "run", gh)
    monkeypatch.setattr(httpx, "AsyncClient", _REAL_CLIENT)  # `_wired` wraps the real one
    return _wired(monkeypatch, tmp_path, server), gh


def _pr(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["pr", "decisions", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _head(n: int = 42) -> str:
    return PR_LINES["head"].format(repo_name="acme/shop", n=n)


def _link(d: dict[str, str]) -> str:
    return f"    {SERVER}/memories?namespace={d['namespace']}&memory={d['key']}"


def _decision_lines(*ds: dict[str, str]) -> list[str]:
    return [x for d in ds for x in (f"  {d['namespace']}/{d['key']}  {d['line']}", _link(d))]


def _apply_line(text: str) -> list[str]:
    """The words of the command `text`'s apply line prints."""
    (found,) = [x for x in text.splitlines() if x.startswith("To apply this block: ")]
    return shlex.split(found.removeprefix("To apply this block: "))


def test_the_command_is_registered() -> None:
    assert "pr" in cli.COMMANDS and "pr" in SDK_COMMANDS


# ------------------------------------------------------------------- the PR and its runs


def test_no_run_exits_1(monkeypatch, tmp_path, checkout, capsys) -> None:
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer(runs=[], runs_from=[], decisions=[])))
    code, out, err = _pr(capsys, "42", "--namespace", "coding")
    assert (code, err) == (1, "")
    assert out == (
        f"{_head()}no Loom run is linked to it and none of your runs reported branch feat/x; "
        "pass --run <id> (loom runs list --namespace coding lists runs).\n"
    )
    (sent,) = server.sent
    assert {k: sent[k] for k in ("repo", "pr_number", "branch", "body")} == {
        "repo": REPO,
        "pr_number": 42,
        "branch": "feat/x",
        "body": BODY,  # sent as gh read it: the server reads CRLF as LF
    }


def test_runs_no_decisions_exit_0(monkeypatch, tmp_path, checkout, capsys) -> None:
    _wire(monkeypatch, tmp_path, _Server(_answer(decisions=[])))
    assert _pr(capsys, "42") == (
        0,
        f"{_head()}its runs ({RUN}) recorded no decisions; nothing to add.\n",
        "",
    )
    gone = {"superseded": 1, "retired": 1, "expired": 0}
    _wire(monkeypatch, tmp_path, _Server(_answer(decisions=[], not_current=gone)))
    assert _pr(capsys, "42") == (
        0,
        f"{_head()}its runs recorded 2 decisions, none current (1 superseded, 1 withdrawn); "
        "nothing to add.\n",
        "",
    )


def test_a_pr_with_more_than_100_files_reads_every_page(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    def view(changed: int) -> tuple[int, str]:
        shown = [{"path": f"src/f{i}.py"} for i in range(100)]
        return 0, json.dumps({**VIEW, "files": shown, "changedFiles": changed})

    def pages(count: int) -> tuple[int, str]:
        return 0, "".join(f"src/f{i}.py\n" for i in range(count))

    # gh gets GH_TIMEOUT_S a page of the list, up to GitHub's 30 pages.
    for changed, listed, sent_count, complete, pages_read in (
        (150, 150, 150, True, 2),
        (3500, 3000, 3000, False, 30),
    ):
        gh = _Gh({"pr view": view(changed)})
        gh.replies["api --paginate"] = pages(listed)
        server, _ = _wire(monkeypatch, tmp_path, _Server(_answer()), gh)
        assert _pr(capsys, "42")[0] == 0
        (api,) = gh.named("api")
        assert api[api.index("--hostname") + 1] == "github.com"
        assert "repos/acme/shop/pulls/42/files?per_page=100" in api
        assert gh.timeouts["api --paginate"] == cli_pr_decisions.GH_TIMEOUT_S * pages_read
        (sent,) = server.sent
        assert (len(sent["pr_files"]), sent["pr_files_complete"]) == (sent_count, complete)

    gh = _Gh({"pr view": view(150)})
    gh.replies["api --paginate"] = (1, "", "HTTP 502")
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer()), gh)
    assert _pr(capsys, "42")[0] == 0
    (sent,) = server.sent
    assert (len(sent["pr_files"]), sent["pr_files_complete"]) == (100, False)


def test_a_pr_with_100_files_or_fewer_makes_no_api_call(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    server, gh = _wire(monkeypatch, tmp_path, _Server(_answer()))
    assert _pr(capsys, "42")[0] == 0
    assert gh.named("api") == []
    (sent,) = server.sent
    assert (sent["pr_files"], sent["pr_files_complete"]) == (["src/upload.py"], True)


def test_unnumbered_finds_the_branch_pr_and_names_branch_runs(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    runs = ["cc-a", "cc-b"]
    answer = _added(decisions=[D1], added=[D1], runs=runs, runs_from=["branch", "branch"])
    server, gh = _wire(monkeypatch, tmp_path, _Server(answer))
    code, out, _ = _pr(capsys)
    assert code == 0
    (listed,) = gh.named("pr list")
    assert listed[listed.index("--head") + 1] == "feat/x"
    assert listed[listed.index("--state") + 1] == "open"
    assert listed[listed.index("--repo") + 1] == REPO
    (sent,) = server.sent
    assert (sent["pr_number"], sent["branch"]) == (42, "feat/x")
    lines = out.splitlines()
    assert lines[:3] == [
        f"{_head()}1 decision from runs cc-a, cc-b (yours, on branch feat/x)",
        *_decision_lines(D1),
    ]
    assert lines[3] == "Using runs cc-a, cc-b (yours, on branch feat/x); pass --run to choose."


def test_unnumbered_keeps_the_pr_pushed_from_origin(monkeypatch, tmp_path, capsys) -> None:
    # A fork's checkout on main, gh's default the upstream: other forks' PRs from main too.
    _checkout(monkeypatch, tmp_path, "main", "git@github.com:Fork/shop.git")

    def listed(n: int, owner: str) -> dict[str, Any]:
        url = f"https://{REPO}/pull/{n}"
        owned = {"headRepositoryOwner": {"login": owner}}
        return {**LISTED, "number": n, "url": url, "headRefName": "main", **owned}

    gh = _Gh({"pr list": (0, json.dumps([listed(57, "stranger"), listed(43, "fork")]))})
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer()), gh)
    code, out, _ = _pr(capsys)
    assert code == 0 and out.startswith(_head(43))
    (call,) = gh.named("pr list")
    assert call[call.index("--head") + 1] == "main"
    assert call[call.index("--limit") + 1] == str(cli_pr_decisions.BRANCH_PRS_READ)
    assert "headRepositoryOwner" in call[call.index("--json") + 1].split(",")
    assert server.sent[0]["pr_number"] == 43

    # Only a stranger's PR from main: none of this checkout's, so the block to paste.
    gh = _Gh({"pr list": (0, json.dumps([listed(57, "stranger")]))})
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer(body=None)), gh)
    code, out, _ = _pr(capsys)
    assert code == 0 and out.startswith("No open PR for branch main in github.com/acme/shop;")
    assert server.sent[0]["pr_number"] == 0 and "body" not in server.sent[0]
    assert _pr(capsys, "--apply")[0] == 1 and gh.named("pr edit") == []


@pytest.mark.parametrize("remote", ["me", "https://github.com/me/shop.git"])
def test_unnumbered_keeps_the_pr_pushed_from_the_push_remote(
    monkeypatch, tmp_path, capsys, remote: str
) -> None:
    # Cloned from upstream, the branch pushed to a fork: `git push -u me feat/x`, or the
    # fork's URL in place of a remote, as `gh pr checkout` sets for a fork's PR. gh's own
    # lookup of the branch's PR reads the head owner from either, not from origin.
    work = _checkout(monkeypatch, tmp_path, "feat/x", "https://github.com/acme/shop.git")
    if remote == "me":
        git(work, "remote", "add", "me", "git@github.com:me/shop.git")
    git(work, "config", "branch.feat/x.remote", remote)
    git(work, "config", "branch.feat/x.merge", "refs/heads/feat/x")
    upstream = {**LISTED, "number": 57, "url": f"https://{REPO}/pull/57"}
    mine = {**LISTED, "headRepositoryOwner": {"login": "me"}}
    gh = _Gh({"pr list": (0, json.dumps([upstream, mine]))})
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer()), gh)
    code, out, _ = _pr(capsys)
    assert code == 0 and out.startswith(_head())
    assert (server.sent[0]["pr_number"], server.sent[0]["body"]) == (42, BODY)
    assert _pr(capsys, "--apply")[:2] == (0, f"{_head()}{PR_LINES['current']}\n")


def test_unnumbered_reads_the_head_owner_of_a_nested_origin_as_its_first_path_part(
    monkeypatch, tmp_path, capsys
) -> None:
    """Fails when the branch's PR picked in a checkout whose origin's path has more than
    two parts is one whose head owner is another part of that path than its first, the
    owner of the origin's `host/owner/name`: with no remote the branch is pushed to,
    and with the origin as that remote."""
    work = _checkout(monkeypatch, tmp_path, "feat/x", "https://git.example/acme/1234/api.git")
    owned = {"headRepositoryOwner": {"login": "1234"}}
    other = {**LISTED, "number": 57, "url": f"https://{REPO}/pull/57", **owned}
    gh = _Gh({"pr list": (0, json.dumps([other, LISTED]))})
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer()), gh)
    assert _pr(capsys, "--repo", REPO)[1].startswith(_head())
    git(work, "config", "branch.feat/x.remote", "origin")
    git(work, "config", "branch.feat/x.merge", "refs/heads/feat/x")
    assert _pr(capsys, "--repo", REPO)[1].startswith(_head())
    assert [body["pr_number"] for body in server.sent] == [42, 42]


def test_number_from_another_branch_uses_the_prs_head(monkeypatch, tmp_path, capsys) -> None:
    _checkout(monkeypatch, tmp_path, "main", "https://github.com/acme/shop.git")
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer()))
    assert _pr(capsys, "42")[0] == 0
    assert server.sent[0]["branch"] == "feat/x"


def test_no_open_pr_prints_the_block_and_apply_exits_1(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    gh = _Gh({"pr list": (0, "[]")})
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer(body=None)), gh)
    code, out, err = _pr(capsys)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "No open PR for branch feat/x in github.com/acme/shop; paste this when you open it, "
        "or pass --repo <host/owner/name> if it is open in another repository.",
        *BLOCK.splitlines(),
    ]
    (sent,) = server.sent
    assert "body" not in sent and (sent["pr_number"], sent["branch"]) == (0, "feat/x")

    code, out, err = _pr(capsys, "--apply")
    assert (code, out) == (1, "")
    assert err == (
        "No open PR for branch feat/x in github.com/acme/shop; open it first or pass "
        "--repo <host/owner/name>, or run without --apply to print the block.\n"
    )
    assert len(server.sent) == 1 and gh.named("pr edit") == []


def test_outside_a_checkout_without_a_number_names_the_pr(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    server, gh = _wire(monkeypatch, tmp_path, _Server(_answer()))
    for apply in ([], ["--apply"]):
        code, out, err = _pr(capsys, "--repo", REPO, *apply)
        assert (code, out) == (2, "")
        assert err == (
            "No branch to look up outside a checkout; name the PR: "
            "loom pr decisions <n> --repo github.com/acme/shop\n"
        )
    # The command repeats the runs, the namespace and the session it was given.
    scope = ["--run", "cc-other", "--namespace", "coding", "--org", "acme"]
    code, _, err = _pr(capsys, "--repo", REPO, *scope)
    assert code == 2
    assert err.endswith(f"loom pr decisions <n> --repo github.com/acme/shop {' '.join(scope)}\n")
    assert gh.calls == [] and server.sent == []


def test_a_detached_head_has_no_branch(monkeypatch, tmp_path, checkout, capsys) -> None:
    git(checkout, "checkout", "--detach")
    server, gh = _wire(monkeypatch, tmp_path, _Server(_answer()))
    for apply in ([], ["--apply"]):
        assert _pr(capsys, *apply) == (
            2,
            "",
            "No branch to look up on a detached HEAD; name the PR: "
            "loom pr decisions <n> --repo github.com/acme/shop\n",
        )
    assert gh.named("pr") == [] and server.sent == []

    # A named PR on GitHub has its own head branch.
    assert _pr(capsys, "42")[0] == 0
    assert server.sent[0]["branch"] == "feat/x"


def test_another_forge_on_a_detached_head_sends_no_branch(monkeypatch, tmp_path, capsys) -> None:
    work = _checkout(monkeypatch, tmp_path, "feat/x", "https://codeberg.org/acme/shop.git")
    git(work, "checkout", "--detach")
    answer = _answer(body=None, forge="forgejo", runs=[], runs_from=[], decisions=[])
    server, gh = _wire(monkeypatch, tmp_path, _Server(answer))
    assert _pr(capsys, "12") == (
        1,
        f"{_head(12)}no Loom run is linked to it; pass --run <id> (loom runs list "
        "--namespace local lists runs).\n",
        "",
    )
    assert server.sent[0]["branch"] == "" and gh.calls == []


def test_no_open_pr_and_no_run_exits_1(monkeypatch, tmp_path, checkout, capsys) -> None:
    gh = _Gh({"pr list": (0, "[]")})
    answer = _answer(body=None, runs=[], runs_from=[], decisions=[])
    _wire(monkeypatch, tmp_path, _Server(answer), gh)
    code, out, err = _pr(capsys)
    assert (code, err) == (1, "")
    assert out == (
        "Branch feat/x of acme/shop: no Loom run is linked to it and none of your runs "
        "reported branch feat/x; pass --run <id> (loom runs list --namespace local lists "
        "runs).\n"
    )


def test_all_private_names_each_keys_namespace(monkeypatch, tmp_path, checkout, capsys) -> None:
    a, b = "decision:aaaaaaaaaaaaaaaa", "decision:bbbbbbbbbbbbbbbb"

    def withheld(private: int, sensitive: int, *keys: tuple[str, str]) -> dict[str, Any]:
        rows = [{"key": k, "namespace": ns} for k, ns in keys]
        return {"private": private, "sensitive": sensitive, "private_keys": rows}

    kept = "all kept private ({} for a person, session or branch, {} sensitive); nothing added."
    apply = (
        " A decision kept for a person, session or branch is added once it applies "
        "everywhere, which also serves it to every session in {}:"
    )
    cases = [
        (
            withheld(2, 0, (a, "code-shop"), (b, "coding")),
            [
                f"{_head()}2 decisions, {kept.format(2, 0)}{apply.format('its namespace')}",
                f"  loom memory apply-everywhere {a} --namespace code-shop",
                f"  loom memory apply-everywhere {b} --namespace coding",
            ],
        ),
        (
            withheld(3, 1, (a, "coding"), (b, "coding")),
            [
                f"{_head()}4 decisions, {kept.format(3, 1)}{apply.format('coding')}",
                f"  loom memory apply-everywhere {a} --namespace coding",
                f"  loom memory apply-everywhere {b} --namespace coding",
                "  and 1 more",
            ],
        ),
        (withheld(0, 2), [f"{_head()}2 decisions, {kept.format(0, 2)}"]),
    ]
    for held, expected in cases:
        _wire(monkeypatch, tmp_path, _Server(_answer(decisions=[], withheld=held)))
        code, out, err = _pr(capsys, "42")
        assert (code, err) == (0, "")
        assert out.splitlines() == expected

    # A printed command carries the session options the run was given.
    _wire(monkeypatch, tmp_path, _Server(_answer(decisions=[], withheld=cases[0][0])))
    _, out, _ = _pr(capsys, "42", "--org", "acme")
    assert out.splitlines()[1].endswith(f"{a} --namespace code-shop --org acme")


def test_paste_flow_prints_state_rows_first(monkeypatch, tmp_path, outside, capsys) -> None:
    key = "decision:aaaaaaaaaaaaaaaa"
    held = {"private": 1, "sensitive": 0, "private_keys": [{"key": key, "namespace": "coding"}]}
    answer = _answer(body=None, decisions=[], withheld=held, forge="forgejo")
    server, gh = _wire(monkeypatch, tmp_path, _Server(answer))
    code, out, err = _pr(capsys, "12", "--repo", "codeberg.org/acme/shop")
    assert (code, err) == (0, "")
    assert out.splitlines()[0].startswith(f"{_head(12)}1 decision, all kept private")
    assert out.splitlines()[1] == f"  loom memory apply-everywhere {key} --namespace coding"
    assert "Forgejo" not in out and "loom:decisions" not in out
    assert gh.calls == [] and "body" not in server.sent[0]


# ------------------------------------------------------------------- dry runs


def _emptied() -> dict[str, Any]:
    """D1 superseded by D3 and D2 withdrawn: the block of a description that showed them
    empties."""
    empty = (
        f"<!-- loom:decisions-start v1 keys= sha256=0123456789ab -->\n"
        "### Decisions behind this change\n\nNo current decisions to show here.\n"
        f"<!-- loom:decisions-end\nLoom-Run: {RUN}\n-->"
    )
    return _answer(
        block=empty,
        hash="0123456789ab",
        preview="Decisions behind this change\nNo current decisions to show here.",
        body=f"{BODY}\n{empty}",
        changed=True,
        body_chars=len(BODY) + 1,
        decisions=[],
        removed=[
            {
                "key": D1["key"],
                "line": D1["line"],
                "why": "superseded",
                "successor_line": D3["line"],
            },
            {"key": D2["key"], "line": D2["line"], "why": "retired", "successor_line": ""},
        ],
    )


def test_public_emptying_dry_run_prints_an_apply_command(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    sent_body = f"{BODY}\n{BLOCK}"
    gh = _Gh({"pr view": (0, json.dumps({**VIEW, "body": sent_body}))})
    _, gh = _wire(monkeypatch, tmp_path, _Server(_emptied()), gh)
    code, out, err = _pr(capsys, "42")
    assert code == 0
    assert out.splitlines() == [
        f"{_head()}0 decisions from run {RUN} (linked to the PR)",
        "Preview, as reviewers read it with every decision expanded:",
        "  Decisions behind this change",
        "  No current decisions to show here.",
        "Applying updates the block: adds 0, removes 2; text outside it is unchanged.",
        f"- {D1['line']} (superseded by: {D3['line']})",
        f"- {D2['line']} (withdrawn)",
        "To apply this block: loom pr decisions 42 --repo github.com/acme/shop --apply "
        "--expect 0123456789ab",
    ]
    assert err == PR_LINES["dry_run"] + "\n"
    assert gh.named("pr edit") == []

    code, out, err = _pr(capsys, *_apply_line(out)[3:])
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"{_head()}decisions block emptied:",
        f"- {D1['line']} (superseded by: {D3['line']})",
        f"- {D2['line']} (withdrawn)",
    ]
    assert len(gh.named("pr edit")) == 1


def test_now_private_entry_dry_run_prints_an_apply_command(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    gone = {"key": D2["key"], "line": D2["line"], "why": "private", "successor_line": ""}
    answer = _answer(changed=True, decisions=[D1], removed=[gone], body_chars=len(BODY) - 1)
    _wire(monkeypatch, tmp_path, _Server(answer))
    code, out, _ = _pr(capsys, "42")
    assert code == 0
    assert f"- {D2['line']} (now kept private)" in out.splitlines()
    assert "To apply this block: " in out and "apply-everywhere" not in out


def test_dry_run_lists_what_applying_adds_and_removes(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    gone = {"key": D1["key"], "line": D1["line"], "why": "superseded", "successor_line": ""}
    later = {"key": D2["key"], "line": D2["line"], "why": "a_later_reason", "successor_line": ""}
    answer = _answer(
        changed=True,
        decisions=[D3],
        added=[D3],
        removed=[gone, later],
        body_chars=len(BODY) - 1,
        elsewhere={"count": 2, "prs": [41]},
        redacted=1,
    )
    _wire(monkeypatch, tmp_path, _Server(answer))
    code, out, _ = _pr(capsys, "42")
    assert code == 0
    lines = out.splitlines()
    at = lines.index("Applying updates the block: adds 1, removes 2; text outside it is unchanged.")
    assert lines[at + 1 : at + 5] == [
        f"+ {D3['line']}",
        f"- {D1['line']} (superseded)",  # its successor is not one the caller may read
        f"- {D2['line']}",  # a reason this client has no words for is not named
        "1 span will show as [redacted]; reword the decision in Loom first if that reads badly.",
    ]
    assert lines[at + 5].startswith("To apply this block: ")
    elsewhere = "2 decisions from this session belong to its other PRs (acme/shop#41); not added."
    assert elsewhere in lines


def test_raw_prints_the_block_after_the_apply_command(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    _wire(monkeypatch, tmp_path, _Server(_added()))
    code, out, _ = _pr(capsys, "42", "--raw")
    assert code == 0
    lines = out.splitlines()
    raw = BLOCK.splitlines()
    assert lines[-len(raw) :] == raw
    assert lines[-len(raw) - 1].startswith("To apply this block: ")
    assert "--raw" not in _apply_line(out)


def test_dry_run_of_a_current_block_prints_current(monkeypatch, tmp_path, checkout, capsys) -> None:
    _wire(monkeypatch, tmp_path, _Server(_answer()))
    assert _pr(capsys, "42") == (
        0,
        "\n".join(
            [
                f"{_head()}2 decisions from run {RUN} (linked to the PR)",
                *_decision_lines(D1, D2),
                f"{_head()}decisions block already current; nothing changed.",
            ]
        )
        + "\n",
        "",
    )


def test_dry_run_of_an_edited_block_shows_the_diff_and_overwrite(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    hand = BLOCK.replace("Recorded with", "Edited by hand, recorded with")
    gh = _Gh({"pr view": (0, json.dumps({**VIEW, "body": f"{BODY}\n{hand}"}))})
    answer = _answer(changed=True, edited=True, body=f"{BODY}\n{BLOCK}", body_chars=len(BODY) + 1)
    _wire(monkeypatch, tmp_path, _Server(answer), gh)
    code, out, _ = _pr(capsys, "42")
    assert code == 0
    lines = out.splitlines()
    assert f"{_head()}{PR_LINES['edited']}" in lines
    assert "-Edited by hand, recorded with ClickHouse Loom: run cc-5d1c2e9a." in lines
    assert "+Recorded with ClickHouse Loom: run cc-5d1c2e9a." in lines
    assert _apply_line(out)[-4:] == ["--apply", "--expect", HASH, "--overwrite"]


def test_runs_unread_is_degraded_not_no_run(monkeypatch, tmp_path, checkout, capsys) -> None:
    answer = _answer(runs=[], runs_from=[], decisions=[], degraded=["runs_unread"])
    _, gh = _wire(monkeypatch, tmp_path, _Server(answer))
    for apply in ([], ["--apply"]):
        assert _pr(capsys, "42", *apply) == (
            1,
            f"{_head()}some decisions could not be read (the runs linked to the PR or on its "
            "branch); not applied. Try again.\n",
            "",
        )
    assert gh.named("pr edit") == []


def test_offers_off_prints_off_and_exits_0(monkeypatch, tmp_path, checkout, capsys) -> None:
    """Fails when a repository whose maintainers turned decisions blocks off gets a block,
    an apply, or an exit that reads as a failure."""
    answer = {
        **_answer(block="", hash="", offer_hash="", preview="", decisions=[], runs=[]),
        "inactive_because": ["offers_off"],
    }
    _, gh = _wire(monkeypatch, tmp_path, _Server(answer))
    off = PR_LINES["offers_off"].format(repo_name="acme/shop")
    assert off == "PR decisions blocks are off for acme/shop (set by its maintainers)."
    for apply in ([], ["--apply"]):
        assert _pr(capsys, "42", *apply) == (0, f"{off}\n", "")
    assert gh.named("pr edit") == []


def test_switch_unread_refuses(monkeypatch, tmp_path, checkout, capsys) -> None:
    """Fails when an answer whose switch read failed is applied, or exits 0."""
    _, gh = _wire(monkeypatch, tmp_path, _Server(_added(degraded=["switch_unread"])))
    for apply in ([], ["--apply"]):
        assert _pr(capsys, "42", *apply) == (1, f"{_head()}{PR_LINES['switch_unread']}\n", "")
    assert gh.named("pr edit") == []


def test_degraded_parts_print_as_words(monkeypatch, tmp_path, checkout, capsys) -> None:
    for codes, part in (
        (
            ["decisions_unread:2", "files_unread"],
            "decisions in 2 namespaces, the PR's changed files",
        ),
        (
            ["decisions_unread:1", "links_unread"],
            "decisions in 1 namespace, the other PRs of its runs",
        ),
        (["registry_unread", "a_later_part"], "the repository registry, another part"),
    ):
        _wire(monkeypatch, tmp_path, _Server(_added(degraded=codes)))
        code, out, err = _pr(capsys, "42")
        assert code == 1
        assert (
            out == f"{_head()}some decisions could not be read ({part}); not applied. Try again.\n"
        )
        assert not any(c.split(":")[0] in out + err for c in codes)


def test_dry_run_refuses_what_apply_refuses(monkeypatch, tmp_path, checkout, capsys) -> None:
    for degraded, said in (
        (["decisions_unread:1"], PR_LINES["degraded"].format(part="decisions in 1 namespace")),
        (["block_markers_broken"], PR_LINES["broken"]),
        (["body_too_long"], PR_LINES["too_long"].format(chars="65,102")),
    ):
        answer = _added(degraded=degraded, body_chars=65_102)
        _wire(monkeypatch, tmp_path, _Server(answer))
        assert _pr(capsys, "42") == (1, f"{_head()}{said}\n", "")
    assert "65,102 without it" in PR_LINES["too_long"].format(chars="65,102")


def test_json_prints_the_answer_and_exits_by_the_same_rules(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    answer = _answer(runs=[], runs_from=[], decisions=[])
    _wire(monkeypatch, tmp_path, _Server(answer))
    code, out, err = _pr(capsys, "42", "--json")
    assert (code, json.loads(out), err) == (1, answer, "")


def test_json_of_a_changed_block_prints_the_answer_alone(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    answer = _added()
    _, gh = _wire(monkeypatch, tmp_path, _Server(answer))
    code, out, err = _pr(capsys, "42", "--json")
    assert (code, json.loads(out), err) == (0, answer, "")  # no note of an unprinted command
    assert gh.named("pr edit") == []

    # With --apply it still writes through gh.
    code, out, err = _pr(capsys, "42", "--json", "--apply")
    assert (code, json.loads(out), err) == (0, answer, "")
    assert len(gh.named("pr edit")) == 1


def test_a_field_the_server_did_not_apply_is_named(monkeypatch, tmp_path, checkout, capsys) -> None:
    _wire(monkeypatch, tmp_path, _Server(_answer(ignored_args=["run_id"])))
    code, _, err = _pr(capsys, "42", "--run", "mcp-" + "0" * 40)
    assert (code, err) == (0, "not applied by the server: run_id\n")


# ------------------------------------------------------------------- repositories and gh


def test_other_repository_exits_2(monkeypatch, tmp_path, checkout, capsys) -> None:
    gh = _Gh({"pr view": (0, json.dumps({**VIEW, "url": "https://github.com/fork/shop/pull/42"}))})
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer()), gh)
    code, out, err = _pr(capsys, "42", "--apply")
    assert (code, out) == (2, "")
    assert err == (
        "gh resolves PR 42 in this checkout to github.com/fork/shop, not "
        "github.com/acme/shop; pass --repo github.com/acme/shop.\n"
    )
    assert server.sent == [] and gh.named("pr edit") == []


def test_fork_without_default_names_the_fork(monkeypatch, tmp_path, capsys) -> None:
    _checkout(monkeypatch, tmp_path, "feat/x", "git@github.com:fork/shop.git")
    missing = {"detail": {"code": "NOT_FOUND", "message": "No repository you can read"}}
    fork_view = {**VIEW, "url": "https://github.com/fork/shop/pull/42"}
    gh = _Gh(
        {
            "repo set-default": (1, "", "no default repository has been set"),
            "pr view": (0, json.dumps(fork_view)),
        }
    )
    server, _ = _wire(monkeypatch, tmp_path, _Server((404, missing)), gh)
    code, out, err = _pr(capsys, "42")
    assert (code, out) == (2, "")
    assert err == (
        "github.com/fork/shop is not a repository you can read in Loom; pass "
        "--repo <host/owner/name>.\n"
    )
    assert server.sent[0]["repo"] == "github.com/fork/shop"

    # gh's default names the upstream, and so does --repo: the command acts on it.
    no_default = _Gh({"repo set-default": (1, "")})
    for argv, gh in (([], _Gh()), (["--repo", REPO], no_default)):
        server, _ = _wire(monkeypatch, tmp_path, _Server(_answer()), gh)
        assert _pr(capsys, "42", *argv)[0] == 0
        assert server.sent[0]["repo"] == REPO
        (viewed,) = gh.named("pr view")
        assert viewed[viewed.index("--repo") + 1] == REPO


def test_a_repo_that_names_no_host_is_not_readable(monkeypatch, tmp_path, outside, capsys) -> None:
    server, gh = _wire(monkeypatch, tmp_path, _Server(_answer()))
    assert _pr(capsys, "42", "--repo", "acme/shop") == (
        2,
        "",
        "acme/shop is not a repository you can read in Loom; pass --repo <host/owner/name>.\n",
    )
    code, _, err = _pr(capsys, "42", "--repo", "https://sam:tok@github.com/acme")
    assert code == 2 and "tok" not in err
    assert gh.calls == [] and server.sent == []


# What the command says of a `--repo`, and of an origin, with no host/owner/name that
# holds `://`, an `@`, a `?` or a `#`.
TAKEN = (
    "a host/owner/name with no @, ? or #, or a URL of a host, an owner and a name with "
    "no @, ? or # after the host; loom pr decisions takes no other name.\n"
)
REPO_NOT_NAMED = f"--repo names no repository: pass {TAKEN}"
ORIGIN_NOT_NAMED = f"this checkout's origin names no repository: pass --repo with {TAKEN}"


@pytest.mark.parametrize(
    "repo",
    [
        " https://ci:made-up@git.example/acme ",
        "https://git.example/api",
        "ci:made/up/more@git.example/acme/api",
        "https://made/up@git.example/api",
        "https://git.example/acme/api.git?name=made-up",
        "git.example/acme/api#made-up",
        "ci:made-up@git.example/api",
        "git.example/team/name@v2",
    ],
)
def test_a_repo_that_names_no_repository_is_not_printed(
    monkeypatch, tmp_path, outside, capsys, repo: str
) -> None:
    """Fails when `--repo` with a value that names no host/owner/name and holds `://`,
    an `@`, a `?` or a `#` calls gh or sends a request, when its line holds a part of
    the value, or when the line offers a name the command does not take."""
    server, gh = _wire(monkeypatch, tmp_path, _Server(_answer()))
    assert _pr(capsys, "42", "--repo", repo) == (2, "", REPO_NOT_NAMED)
    assert gh.calls == [] and server.sent == []


@pytest.mark.parametrize(
    "origin",
    ["https://git.example/team/name@v2.git", "https://made/up@git.example/acme/api.git"],
)
def test_a_checkout_whose_origin_names_no_repository_is_told_what_repo_takes(
    monkeypatch, tmp_path, capsys, origin: str
) -> None:
    """Fails when the command, run with no `--repo` in a checkout whose origin has no
    repository identity, calls gh or sends a request, prints a part of the origin, or
    ends otherwise than with exit 2 and the line that says to pass `--repo` and which
    forms it takes."""
    _checkout(monkeypatch, tmp_path, "feat/x", origin)
    server, gh = _wire(monkeypatch, tmp_path, _Server(_answer()))
    assert _pr(capsys, "42") == (2, "", ORIGIN_NOT_NAMED)
    assert gh.calls == [] and server.sent == []


def test_a_repo_url_reaches_gh_the_server_and_the_apply_command_without_its_user_info(
    monkeypatch, tmp_path, outside, capsys
) -> None:
    """Fails when a word gh is called with, the request sent to `decision.pr_block` or a
    line a dry run prints for `--repo <url>`, the apply command among them, holds the user
    info of the URL, or when one of them names another repository than the URL's host,
    owner and name."""
    server, gh = _wire(monkeypatch, tmp_path, _Server(_added()))
    code, out, err = _pr(capsys, "42", "--repo", "https://ci:made-up@github.com/acme/shop.git")
    assert code == 0
    assert [body["repo"] for body in server.sent] == [REPO]
    (viewed,) = gh.named("pr view")
    assert viewed[viewed.index("--repo") + 1] == REPO
    applying = _apply_line(out)
    assert applying[applying.index("--repo") + 1] == REPO
    said = (json.dumps(server.sent), json.dumps(gh.calls), out, err)
    assert not any(mark in text for text in said for mark in USER_INFO_MARKS)


@pytest.mark.parametrize(
    "auth", [(1, "", "not logged in"), FileNotFoundError("gh"), subprocess.TimeoutExpired("gh", 20)]
)
def test_gh_missing_signed_out_or_slow_exits_2(
    monkeypatch, tmp_path, checkout, capsys, auth: _Reply
) -> None:
    server, _ = _wire(monkeypatch, tmp_path, _Server(_answer()), _Gh({"auth status": auth}))
    assert _pr(capsys, "42", "--apply") == (
        2,
        "",
        "gh is missing or not signed in to github.com: run gh auth login --hostname github.com.\n",
    )
    assert server.sent == []


def test_older_server(monkeypatch, tmp_path, checkout, capsys) -> None:
    server, gh = _wire(monkeypatch, tmp_path, _Server(_answer(), ops=()))
    assert _pr(capsys, "42", "--repo", REPO) == (
        2,
        "",
        "loom pr decisions needs a newer Loom server (decision.pr_block).\n",
    )
    assert server.sent == [] and gh.calls == []


def test_forgejo_makes_no_gh_call(monkeypatch, tmp_path, capsys) -> None:
    _checkout(monkeypatch, tmp_path, "feat/x", "https://codeberg.org/acme/shop.git")
    answer = _answer(body=None, forge="forgejo")
    server, gh = _wire(monkeypatch, tmp_path, _Server(answer))
    pasted = (
        "acme/shop is on Forgejo: paste the block above at the end of the description of PR "
        "12; --apply works on GitHub only."
    )
    assert _pr(capsys, "12") == (0, "\n".join([*BLOCK.splitlines(), pasted]) + "\n", "")
    assert _pr(capsys, "12", "--apply")[0] == 1
    unnumbered = "On Forgejo, name the PR: loom pr decisions <n>. Paste this when you open it:"
    assert _pr(capsys) == (0, "\n".join([unnumbered, *BLOCK.splitlines()]) + "\n", "")
    assert [(s["pr_number"], s["branch"], "body" in s) for s in server.sent] == [
        (12, "feat/x", False),
        (12, "feat/x", False),
        (0, "feat/x", False),
    ]
    # Another host is named as it is.
    _wire(monkeypatch, tmp_path, _Server(_answer(body=None, forge="")), gh)
    _, out, _ = _pr(capsys, "12", "--repo", "git.example.com/acme/shop")
    assert out.splitlines()[-1].startswith("acme/shop is on git.example.com: ")
    assert gh.calls == []


def test_a_checkout_of_a_nested_repository_is_sent_as_its_host_owner_and_name(
    monkeypatch, tmp_path, capsys
) -> None:
    """Fails when the repository sent or printed for a checkout whose origin's path has
    more than two parts is another text than the `host/owner/name` a `--repo` of the
    origin's URL names, the first three parts of its reduction, or holds a part of the
    user info."""
    url = "https://ci:made-up@git.example/acme/1234/api.git"
    _checkout(monkeypatch, tmp_path, "feat/x", url)
    server, gh = _wire(monkeypatch, tmp_path, _Server(_answer(body=None, forge="")))
    for argv in (["12"], ["12", "--repo", url]):
        code, out, _ = _pr(capsys, *argv)
        assert code == 0 and out.splitlines()[-1].startswith("acme/1234 is on git.example: ")
        assert server.sent[-1]["repo"] == "git.example/acme/1234"
    assert gh.calls == [] and "made-up" not in json.dumps(server.sent)


@pytest.mark.parametrize(
    ("url", "repo"),
    [
        ("git@git.example:acme/api:1234", "git.example/acme/api:1234"),
        ("https://git.example/acme/api.git.git", "git.example/acme/api.git"),
    ],
)
def test_a_checkout_is_sent_as_the_host_owner_and_name_a_repo_of_its_origin_names(
    monkeypatch, tmp_path, capsys, url: str, repo: str
) -> None:
    """Fails when the repository sent for a checkout is another text than the
    `host/owner/name` a `--repo` of the origin's URL names: the first three parts of
    the checkout's remote as they stand, for an origin whose reduction keeps a `:` or
    a `.git` in a part."""
    _checkout(monkeypatch, tmp_path, "feat/x", url)
    server, gh = _wire(monkeypatch, tmp_path, _Server(_answer(body=None, forge="")))
    for argv in (["12"], ["12", "--repo", url]):
        assert _pr(capsys, *argv)[0] == 0
        assert server.sent[-1]["repo"] == repo
    assert gh.calls == []


# ------------------------------------------------------------------- applying


def test_public_flow_expect_and_changed(monkeypatch, tmp_path, checkout, capsys) -> None:
    server, gh = _wire(monkeypatch, tmp_path, _Server(_added(redacted=1)))
    code, out, err = _pr(capsys, "42")
    assert code == 0 and err == PR_LINES["dry_run"] + "\n"
    lines = out.splitlines()
    preview = lines.index("Preview, as reviewers read it with every decision expanded:")
    assert lines[preview + 1 : preview + 5] == [f"  {x}" if x else "" for x in PREVIEW.splitlines()]
    assert (
        "Applying adds the block at the end of the description; text outside it is unchanged."
        in lines
    )
    assert (
        "1 span will show as [redacted]; reword the decision in Loom first if that reads badly."
        in lines
    )
    command = _apply_line(out)
    assert command[:6] == ["loom", "pr", "decisions", "42", "--repo", REPO]
    assert command[6:] == ["--apply", "--expect", HASH]

    # A decision changed in between: the block is not the one shown.
    server.reply = _added(hash="ffff00001111")
    code, out, err = _pr(capsys, *command[3:])
    assert (code, err) == (1, "")
    assert out == f"{_head()}{PR_LINES['changed']}\n"
    assert gh.named("pr edit") == []


def test_edited_needs_overwrite(monkeypatch, tmp_path, checkout, capsys) -> None:
    hand = BLOCK.replace("Recorded with", "Edited by hand, recorded with")
    gh = _Gh({"pr view": (0, json.dumps({**VIEW, "body": f"{BODY}\n{hand}"}))})
    answer = _answer(changed=True, edited=True, body=f"{BODY}\n{BLOCK}", body_chars=len(BODY) + 1)
    _wire(monkeypatch, tmp_path, _Server(answer), gh)
    code, out, _ = _pr(capsys, "42", "--apply")
    assert code == 1
    lines = out.splitlines()
    assert lines[0] == f"{_head()}{PR_LINES['edited']}"
    assert "+Recorded with ClickHouse Loom: run cc-5d1c2e9a." in lines
    assert gh.named("pr edit") == []

    code, out, _ = _pr(capsys, "42", "--apply", "--overwrite")
    assert code == 0 and len(gh.named("pr edit")) == 1
    assert out.splitlines()[0] == f"{_head()}decisions block updated (2 shown): added 0, removed 0"


def test_second_apply_is_current(monkeypatch, tmp_path, checkout, capsys, piped) -> None:
    _, gh = _wire(monkeypatch, tmp_path, _Server(_answer(offer_hash="aaaaaaaaaaaa")))
    assert _pr(capsys, "42", "--apply") == (
        0,
        f"{_head()}decisions block already current; nothing changed.\n",
        "",
    )
    assert gh.named("pr edit") == []
    assert json.loads(piped.read_text())[f"{REPO}#42"]["hash"] == "aaaaaaaaaaaa"


def test_nothing_to_show_on_apply_stores_the_offer_hash(
    monkeypatch, tmp_path, checkout, capsys, piped
) -> None:
    answer = _answer(decisions=[], changed=False, offer_hash="cccccccccccc")
    _, gh = _wire(monkeypatch, tmp_path, _Server(answer))
    assert _pr(capsys, "42", "--apply") == (
        0,
        f"{_head()}its runs ({RUN}) recorded no decisions; nothing to add.\n",
        "",
    )
    assert gh.named("pr edit") == []
    assert json.loads(piped.read_text())[f"{REPO}#42"]["hash"] == "cccccccccccc"


def test_body_goes_through_a_0600_file(monkeypatch, tmp_path, checkout, capsys, piped) -> None:
    written: list[tuple[str, int, str]] = []

    def edit(argv: list[str]) -> tuple[int, str]:
        path = argv[argv.index("--body-file") + 1]
        with open(path, encoding="utf-8", newline="") as f:
            written.append((path, stat.S_IMODE(os.stat(path).st_mode), f.read()))
        return 0, ""

    gh = _Gh({"pr edit": edit})
    server, _ = _wire(monkeypatch, tmp_path, _Server(_added(offer_hash="bbbbbbbbbbbb")), gh)
    code, out, err = _pr(capsys, "42", "--apply")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"{_head()}decisions block added (2 decisions):",
        f"+ {D1['line']}",
        f"+ {D2['line']}",
    ]
    ((path, mode, text),) = written
    assert (mode, text) == (0o600, f"{BODY}\n{BLOCK}")
    assert Path(path).parent == piped.parent and not Path(path).exists()
    (edited,) = gh.named("pr edit")
    assert edited[:4] == ["pr", "edit", "42", "--repo"] and edited[4] == REPO
    assert server.sent[0]["body"] == BODY
    assert json.loads(piped.read_text())[f"{REPO}#42"]["hash"] == "bbbbbbbbbbbb"


def test_a_failed_edit_exits_2_and_keeps_the_state(
    monkeypatch, tmp_path, checkout, capsys, piped
) -> None:
    gh = _Gh({"pr edit": (1, "", "HTTP 403: Resource not accessible")})
    _wire(monkeypatch, tmp_path, _Server(_added()), gh)
    assert _pr(capsys, "42", "--apply") == (2, "", "HTTP 403: Resource not accessible\n")
    assert not piped.exists()


def test_an_edit_gh_does_not_answer_exits_2(monkeypatch, tmp_path, checkout, capsys, piped) -> None:
    gh = _Gh({"pr edit": subprocess.TimeoutExpired("gh", cli_pr_decisions.GH_TIMEOUT_S)})
    _wire(monkeypatch, tmp_path, _Server(_added()), gh)
    assert _pr(capsys, "42", "--apply") == (
        2,
        "",
        "gh did not answer within 20 s; the description may have been written. Run the "
        "command again to check.\n",
    )
    assert not piped.exists()


def test_a_state_folder_that_cannot_be_made_exits_2(
    monkeypatch, tmp_path, checkout, capsys
) -> None:
    # A file where ~/.loom goes: refused for every user, root included.
    blocked = tmp_path / "blocked"
    blocked.write_text("")
    monkeypatch.setattr(pr_offer_state, "STATE_PATH", blocked / ".loom" / "pr-decisions.json")
    _, gh = _wire(monkeypatch, tmp_path, _Server(_added()))
    code, out, err = _pr(capsys, "42", "--apply")
    assert (code, out) == (2, "")
    before, _, after = PR_LINES["no_body_file"].partition("{error}")
    assert err.startswith(before) and err.endswith(f"{after}\n") and str(blocked) in err
    assert len(err.splitlines()) == 1 and gh.named("pr edit") == []


def test_a_run_named_with_run_stores_no_offer_hash(
    monkeypatch, tmp_path, checkout, capsys, piped
) -> None:
    server, gh = _wire(monkeypatch, tmp_path, _Server(_added()))
    code, out, _ = _pr(capsys, "42", "--run", "cc-other", "--namespace", "coding")
    assert code == 0
    command = _apply_line(out)
    assert command[6:10] == ["--run", "cc-other", "--namespace", "coding"]
    assert server.sent[0]["run_id"] == "cc-other"
    assert _pr(capsys, *command[3:])[0] == 0
    assert len(gh.named("pr edit")) == 1 and not piped.exists()


def test_state_file_prunes_after_90_days(piped) -> None:
    now = datetime.now(UTC)
    piped.parent.mkdir(parents=True)

    def at(days: int) -> str:
        return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    piped.write_text(
        json.dumps(
            {
                f"{REPO}#1": {"hash": "111111111111", "at": at(91)},
                f"{REPO}#2": {"hash": "222222222222", "at": at(89)},
                f"{REPO}#3": {"hash": "333333333333"},
                f"{REPO}#4": "not an entry",
            }
        )
    )
    pr_offer_state.remember(REPO, 5, "")
    stored = json.loads(piped.read_text())
    assert sorted(stored) == [f"{REPO}#2", f"{REPO}#5"]
    assert stored[f"{REPO}#5"]["hash"] == ""
    assert abs(datetime.fromisoformat(stored[f"{REPO}#5"]["at"]) - now) < timedelta(minutes=1)
    assert stat.S_IMODE(piped.stat().st_mode) == 0o600

    piped.write_text("{not json")
    pr_offer_state.remember(REPO, 6, "666666666666")
    assert sorted(json.loads(piped.read_text())) == [f"{REPO}#6"]
