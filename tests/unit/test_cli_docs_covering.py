"""`loom docs covering` over a scripted server: exactly one of a path, `--symbol` and
`--changed`; the repository from `--repo` or the checkout's origin; rows labelled by their
mark's trust class and worded reasons a hook leaves them out; the overflow line a shell
splits back into its words; `--changed` against the trunk with a summary of the files
left uncovered, at most 200 files and 8 calls at a time; and exit 2 for an unknown
repository, a refusal and a server without the op."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom.cli_docs_covering import CHANGED_CALLS, CHANGED_FILES_MAX

from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.docs_cli import (
    BASE_URL,
    NoRepository,
    Reply,
    ScriptedServer,
    Wire,
    checkout,
    docs,
    holds_user_info,
    wiring,
)
from tests.unit.test_checkout import SENT, reads_alike

OP = "knowledge.covering"
FILE = "src/auth/token.ts"
CHECKED = "Loom has checked widgets up to a1b2c3d4e5f6"


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    return wiring(monkeypatch, tmp_path)


def covering(wired: Wire, *answers: Reply, **replies: list[Reply]) -> ScriptedServer:
    """A server whose knowledge.covering answers `answers` in turn."""
    server = ScriptedServer(**replies)
    server.replies[OP] = list(answers)
    return wired(server)


class ByPath(ScriptedServer):
    """Answers knowledge.covering by the path asked, whatever order the calls come in."""

    def __init__(self, answers: dict[str, dict[str, Any]]) -> None:
        super().__init__()
        self.by_path = answers

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != f"/v1/{OP}":
            return super().__call__(request)
        body = json.loads(request.content)
        self.bodies.setdefault(OP, []).append(body)
        return httpx.Response(200, json=self.by_path[body["path"]])


class InFlight(ScriptedServer):
    """Answers every knowledge.covering call with `reply` once the event loop ran the
    others, and counts the most calls in flight at once."""

    def __init__(self, reply: dict[str, Any]) -> None:
        super().__init__()
        self.reply = reply
        self.flying = self.most = 0

    def __call__(self, request: httpx.Request) -> Any:
        if request.url.path != f"/v1/{OP}":
            return super().__call__(request)
        self.bodies.setdefault(OP, []).append(json.loads(request.content))
        return self._answer()  # httpx.MockTransport awaits a coroutine

    async def _answer(self) -> httpx.Response:
        self.flying += 1
        self.most = max(self.most, self.flying)
        await asyncio.sleep(0.001)
        self.flying -= 1
        return httpx.Response(200, json=self.reply)


def row(
    location: str,
    *,
    kind: str = "symbol",
    declared: str = "#validateToken",
    path: str = FILE,
    channel: str = "inline",
    mark: dict[str, Any] | None = None,
    not_in_hook: str = "",
) -> dict[str, Any]:
    return {
        "namespace": "team",
        "source_uri": "specs/auth.md",
        "title": "Auth",
        "text_owner": {"kind": "loom"},
        "location": location,
        "section": "Token validation",
        "section_path": ["Token validation"],
        "section_ordinal": 1,
        "section_sha256": "a" * 64,
        "anchor": {
            "declared": declared,
            "channel": channel,
            "kind": kind,
            "path": path,
            "name": declared.rpartition("#")[2] if kind == "symbol" else "",
            "start_line": 0,
            "end_line": 0,
            "tracks": kind != "glob",
        },
        "rank_class": kind,
        "mark": mark,
        "use_guidance": {"kind": "current"},
        "in_hook": not not_in_hook,
        "not_in_hook": not_in_hook,
    }


def marked(trust: str, note: str) -> dict[str, Any]:
    return {"mark_id": f"m-{trust}", "cause": "code", "trust": trust, "note": note}


def answer(*rows: dict[str, Any], total: int | None = None, **checked: Any) -> dict[str, Any]:
    return {
        "repo": "r1",
        "code_namespace": "widgets",
        "rows": list(rows),
        "total": len(rows) if total is None else total,
        "checked": {"repo": "r1", "state": "checked", "reason": "", "note": CHECKED, **checked},
    }


def unknown() -> dict[str, Any]:
    note = "nope/widgets: not checked (unknown to this server, or you cannot read it)"
    return {
        "repo": "nope/widgets",
        "code_namespace": "",
        "rows": [],
        "total": 0,
        "checked": {
            "repo": "nope/widgets",
            "state": "not_checked",
            "reason": "unknown",
            "note": note,
        },
    }


def test_no_argument_is_a_usage_error(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    server = covering(wired)
    usage = "loom docs covering: name a path, --symbol or --changed\n"
    assert docs(capsys, "covering", "--repo", "widgets") == (2, "", usage)
    assert docs(capsys, "covering", FILE, "--symbol", "x", "--repo", "widgets") == (2, "", usage)
    assert docs(capsys, "covering", FILE, "--changed", "--repo", "widgets") == (2, "", usage)
    assert server.sent(OP) == []


def test_no_repository_outside_a_checkout_is_a_usage_error(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    covering(wired)
    assert docs(capsys, "covering", FILE) == (
        2,
        "",
        "loom docs covering: name the repository with --repo; this directory is not a "
        "checkout of one\n",
    )


def test_rows_label_by_trust_and_word_reasons(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        row("[specs/auth.md] Auth › Token validation", mark=marked("code_moved", "it moved")),
        row("[specs/auth.md] Auth › Claims", mark=marked("code_changed_body", "its body")),
        row("[specs/auth.md] Auth › Refresh", mark=marked("back", "it is back")),
        row("[specs/auth.md] Auth › Expiry", mark=marked("possibly_stale", "it changed")),
        row("CLAUDE.md › Auth", kind="file", declared=FILE, not_in_hook="host_loaded"),
        row("docs/a.md › A", kind="glob", declared="**/*.ts", channel="frontmatter",
            not_in_hook="glob_without_prefix"),
        row("[team-notes/b.md] B", kind="glob", declared="src/**", channel="frontmatter",
            not_in_hook="not_taken_up"),
    ]  # fmt: skip
    server = covering(wired, answer(*rows))
    code, out, err = docs(capsys, "covering", FILE, "--repo", "widgets")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"{FILE} in widgets: 7 covering sections",
        CHECKED,
        "1. [specs/auth.md] Auth › Token validation  describes validateToken (inline) [code moved]",
        "   it moved",
        "2. [specs/auth.md] Auth › Claims  describes validateToken (inline) [code changed (body)]",
        "   its body",
        "3. [specs/auth.md] Auth › Refresh  describes validateToken (inline) "
        "[code back to anchored text]",
        "   it is back",
        "4. [specs/auth.md] Auth › Expiry  describes validateToken (inline) [possibly stale]",
        "   it changed",
        f"5. CLAUDE.md › Auth  covers {FILE} (inline)",
        "   not in your hook: loaded by the agent already",
        "6. docs/a.md › A  covers **/*.ts (frontmatter)",
        "   not in your hook: glob without a folder",
        "7. [team-notes/b.md] B  covers src/** (frontmatter)",
        "   not in your hook: not taken up",
    ]
    [sent] = server.sent(OP)
    assert {k: sent[k] for k in ("org", "namespace", "path", "repo", "limit")} == {
        "org": "acme",
        "namespace": "local",
        "path": FILE,
        "repo": "widgets",
        "limit": 10,
    }
    assert "namespaces" not in sent and "symbol" not in sent


def test_more_line_quotes_the_path(
    wired: Wire, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = "src/my file's.ts"
    covering(wired, answer(row("[a.md] A"), total=12))
    out = docs(capsys, "covering", path, "--repo", "widgets", "--in", "team")[1].splitlines()
    assert out[0] == f"{path} in widgets: 12 covering sections"
    more = out[-1]
    assert more.startswith("11 more: ")
    argv = shlex.split(more.removeprefix("11 more: "))
    assert argv == ["loom", "docs", "covering", path, "--repo", "widgets", "--org", "acme",
                    "--in", "team", "--limit", "50"]  # fmt: skip

    covering(wired, answer(row("[a.md] A"), total=3))
    out = docs(capsys, "covering", "--symbol", "Invoice.total", "--repo", "widgets")[1]
    assert out.splitlines()[-1] == (
        "2 more: loom docs covering --symbol Invoice.total --repo widgets --org acme --limit 50"
    )
    # The namespace the command was given is the more line's too, as the org (`docs` gives
    # every command --org acme).
    covering(wired, answer(row("[a.md] A"), total=3))
    scoped = ("--repo", "widgets", "--namespace", "team")
    out = docs(capsys, "covering", "--symbol", "Invoice.total", *scoped)[1]
    assert out.splitlines()[-1] == (
        "2 more: loom docs covering --symbol Invoice.total --repo widgets --namespace team "
        "--org acme --limit 50"
    )
    # So are the server and the `loom login` profile it was given.
    login = {"server": BASE_URL, "access_token": "t", "expires_at": int(time.time()) + 3600}
    (tmp_path / "credentials").write_text(json.dumps({"profiles": {"work": login}}))
    covering(wired, answer(row("[a.md] A"), total=3))
    elsewhere = ("--repo", "widgets", "--server", BASE_URL, "--profile", "work")
    out = docs(capsys, "covering", "--symbol", "Invoice.total", *elsewhere)[1]
    assert out.splitlines()[-1] == (
        "2 more: loom docs covering --symbol Invoice.total --repo widgets --org acme "
        f"--server {BASE_URL} --profile work --limit 50"
    )
    # At the largest --limit no command lists more: the last line counts what was listed.
    covering(wired, answer(row("[a.md] A"), row("[b.md] B"), total=60))
    out = docs(capsys, "covering", FILE, "--repo", "widgets", "--limit", "50")[1]
    assert out.splitlines()[-1] == "the nearest 2 of 60 covering sections are listed"


def test_symbol_and_an_empty_answer(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    server = covering(wired, answer())
    assert docs(capsys, "covering", "--symbol", "auth::verify", "--repo", "widgets") == (
        0,
        f"auth::verify in widgets: 0 covering sections\n{CHECKED}\n",
        "",
    )
    assert server.sent(OP)[0]["symbol"] == "auth::verify"
    assert "path" not in server.sent(OP)[0]


def test_unknown_repo_exits_2_with_the_unknown_reason(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    covering(wired, unknown(), unknown())
    note = unknown()["checked"]["note"]
    assert docs(capsys, "covering", FILE, "--repo", "nope/widgets") == (2, f"{note}\n", "")
    code, out, _ = docs(capsys, "covering", FILE, "--repo", "nope/widgets", "--json")
    assert code == 2
    assert json.loads(out)["checked"]["reason"] == "unknown"


def test_in_is_the_ops_namespaces(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    server = covering(wired, answer())
    docs(capsys, "covering", FILE, "--repo", "widgets", "--in", "team", "docs", "--limit", "3")
    sent = server.sent(OP)[0]
    assert (sent["namespaces"], sent["limit"]) == (["team", "docs"], 3)
    with pytest.raises(SystemExit) as stopped:
        docs(capsys, "covering", FILE, "--repo", "widgets", "--limit", "51")
    assert stopped.value.code == 2


def test_older_server_exits_2(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    covering(wired)  # no reply: the 404 of a route the server does not have
    assert docs(capsys, "covering", FILE, "--repo", "widgets") == (
        2,
        "",
        "this server does not support knowledge.covering; nothing was listed\n",
    )


def test_a_refusal_goes_through_fail(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    refused = (403, {"detail": {"code": "FORBIDDEN", "message": "needs reader on team"}})
    covering(wired, refused)
    assert docs(capsys, "covering", FILE, "--repo", "widgets", "--in", "team") == (
        2,
        "",
        "loom docs covering: needs reader on team (FORBIDDEN)\n",
    )


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
    done = subprocess.run(argv, cwd=cwd, env=env, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def test_repository_and_path_come_from_the_checkout(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "widgets"
    checkout(root, "ci@git.example:acme/api.git", {FILE: "export {}\n"})
    monkeypatch.chdir(root / "src" / "auth")
    server = covering(wired, answer(), answer())
    assert docs(capsys, "covering", "token.ts")[0] == 0
    assert docs(capsys, "covering", "src/billing/none.ts")[0] == 0
    first, second = server.sent(OP)
    assert first["repo"] == "git.example/acme/api", "the origin's host/owner/name alone"
    assert first["path"] == FILE, "a file here is named from the checkout's root"
    assert second["path"] == "src/billing/none.ts", "a path not here is taken as written"


def changed_checkout(root: Path) -> None:
    """A checkout whose trunk (`origin/main`) holds one commit, and whose branch changes
    three files, one of them not committed yet."""
    checkout(root, "git@github.com:acme/widgets.git", {"README.md": "x\n", FILE: "a\n"})
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(root, "checkout", "-q", "-b", "work")
    for path in ("src/a.ts", "src/b.ts"):
        (root / path).write_text("new\n")
        git(root, "add", path)
        git(root, "commit", "-q", "-m", path)
    (root / FILE).write_text("changed\n")


def test_changed_lists_each_changed_file(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "widgets"
    changed_checkout(root)
    monkeypatch.chdir(root)
    server = wired(
        ByPath(
            {
                "src/a.ts": answer(
                    row("[a.md] A", kind="file", declared="src/a.ts", path="src/a.ts")
                ),
                "src/b.ts": answer(),
                FILE: answer(row("[t.md] T"), row("[u.md] U")),
            }
        )
    )
    code, out, err = docs(capsys, "covering", "--changed")
    assert (code, err) == (0, "")
    assert sorted(b["path"] for b in server.sent(OP)) == ["src/a.ts", FILE, "src/b.ts"]
    assert out.splitlines() == [
        CHECKED,
        "src/a.ts in widgets: 1 covering section",
        "1. [a.md] A  covers src/a.ts (inline)",
        f"{FILE} in widgets: 2 covering sections",
        "1. [t.md] T  describes validateToken (inline)",
        "2. [u.md] U  describes validateToken (inline)",
        "1 changed file has no covering section",
    ]


def test_changed_base_is_trunk_ref(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "widgets"
    changed_checkout(root)
    monkeypatch.chdir(root)
    bases: list[str | None] = []
    real = __import__("loom._checkout", fromlist=["trunk_ref"]).trunk_ref

    def trunk_ref(at: str | None = None) -> str:
        bases.append(at)
        return real(at)

    monkeypatch.setattr("loom._checkout.trunk_ref", trunk_ref)
    server = wired(ByPath(dict.fromkeys(("src/a.ts", "src/b.ts", FILE), answer())))
    out = docs(capsys, "covering", "--changed", "--json")[1]
    assert len(bases) == 1 and real(str(root)) == "origin/main"
    assert sorted(b["path"] for b in server.sent(OP)) == ["src/a.ts", FILE, "src/b.ts"]
    printed = json.loads(out)
    assert printed["left_out"] == 0
    assert sorted(f["path"] for f in printed["files"]) == ["src/a.ts", FILE, "src/b.ts"]
    assert all(f["answer"] == answer() for f in printed["files"])
    # A named base is the merge base with it: against the first branch commit, two files.
    first = git(root, "rev-list", "--reverse", "origin/main..HEAD").splitlines()[0]
    server = wired(ByPath(dict.fromkeys(("src/b.ts", FILE), answer())))
    assert docs(capsys, "covering", "--changed", first)[1].splitlines()[-1] == (
        "2 changed files have no covering section"
    )
    assert sorted(b["path"] for b in server.sent(OP)) == [FILE, "src/b.ts"]
    assert docs(capsys, "covering", "--changed=-x") == (
        2,
        "",
        "loom docs covering: git could not list this checkout's changes against -x\n",
    )


def test_changed_with_no_change_says_so(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "widgets"
    changed_checkout(root)
    git(root, "checkout", "-q", "--", FILE)
    monkeypatch.chdir(root)
    server = wired(ByPath({}))
    assert docs(capsys, "covering", "--changed", "HEAD") == (
        0,
        "the branch changes no file against HEAD\n",
        "",
    )
    assert server.sent(OP) == []
    out = docs(capsys, "covering", "--changed", "HEAD", "--json")[1]
    assert json.loads(out) == {"files": [], "left_out": 0}


def test_changed_outside_a_checkout_exits_2(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    covering(wired)
    assert docs(capsys, "covering", "--changed", "--repo", "widgets") == (
        2,
        "",
        "loom docs covering: --changed reads a git checkout; this directory is not one\n",
    )


def test_changed_checks_at_most_200_files_8_at_a_time(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "widgets"
    checkout(root, "git@github.com:acme/widgets.git", {"README.md": "x\n"})
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    paths = [f"src/f{n:03}.ts" for n in range(CHANGED_FILES_MAX + 3)]
    (root / "src").mkdir()
    for path in paths:
        (root / path).write_text("new\n")
    git(root, "add", "src")
    monkeypatch.chdir(root)
    server = wired(InFlight(answer()))
    assert docs(capsys, "covering", "--changed") == (
        0,
        f"{CHECKED}\n"
        "3 more changed files were left out; name them one at a time\n"
        "200 changed files have no covering section\n",
        "",
    )
    assert server.sent(OP)[0]["path"] == paths[0], "the first file is asked alone, first"
    assert sorted(b["path"] for b in server.sent(OP)) == paths[:CHANGED_FILES_MAX]
    assert server.most == CHANGED_CALLS

    server = wired(InFlight(answer()))
    code, out, _ = docs(capsys, "covering", "--changed", "--json")
    printed = json.loads(out)
    assert (code, printed["left_out"]) == (0, 3)
    assert [f["path"] for f in printed["files"]] == paths[:CHANGED_FILES_MAX]


def test_changed_stops_at_an_unknown_repository(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "widgets"
    changed_checkout(root)
    monkeypatch.chdir(root)
    note = unknown()["checked"]["note"]
    server = wired(InFlight(unknown()))
    assert docs(capsys, "covering", "--changed") == (2, f"{note}\n", "")
    assert [b["path"] for b in server.sent(OP)] == ["src/a.ts"], "one call, for the first file"

    server = wired(InFlight(unknown()))
    code, out, _ = docs(capsys, "covering", "--changed", "--json")
    assert (code, json.loads(out)) == (
        2,
        {"files": [{"path": "src/a.ts", "answer": unknown()}], "left_out": 0},
    )
    assert len(server.sent(OP)) == 1


# What a `--repo` or an origin that names `git.example/acme/api` is sent and printed as.
NAMED = "git.example/acme/api"
# A reference that holds `://` or an `@` and names that repository: a URL whose user info
# the reader cuts, and two forms it keeps as written.
WITH_A_LOGIN = [
    "https://ci:made-up@git.example/acme/api.git",
    "ci:made-up@git.example/acme/api",
    "ci@git.example:acme/api.git",
]
# One that holds `://`, an `@`, a `?` or a `#` and names no `host/owner/name`.
NOT_NAMED = [
    "https://made/up@git.example/acme/api.git",
    "ci:made-up@git.example/api",
    "https://git.example/acme/api.git?name=made-up",
    "git.example/acme/api#made-up",
]
NOT_NAMED_LINE = (
    "loom docs covering: --repo, or without it the origin of this checkout, names no "
    "repository; pass --repo with the host and path of the repository (no @, ? or #), "
    "its repo:<id> or its code namespace\n"
)


@pytest.mark.parametrize("origin", WITH_A_LOGIN)
def test_the_checkouts_repository_is_asked_for_and_named_by_its_host_owner_and_name(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    origin: str,
) -> None:
    """A path, a path under `--json` and `--changed`, in a checkout whose origin holds a
    login. Fails when the `repo` sent to knowledge.covering is not the origin's
    `host/owner/name` alone, or when the note printed for a repository the server does
    not know, or the answer printed under `--json`, holds another part of the origin."""
    root = tmp_path / "widgets"
    changed_checkout(root)
    git(root, "remote", "set-url", "origin", origin)
    monkeypatch.chdir(root)
    note = f"{NAMED}: not checked: unknown to this server, or you cannot read it"
    server = wired(NoRepository())
    of_path = docs(capsys, "covering", FILE)
    of_changed = docs(capsys, "covering", "--changed")
    code, out, err = docs(capsys, "covering", FILE, "--json")
    assert [(b["repo"], b["path"]) for b in server.sent(OP)] == [
        (NAMED, FILE),
        (NAMED, "src/a.ts"),
        (NAMED, FILE),
    ]
    assert of_path == of_changed == (2, f"{note}\n", "")
    assert (code, err) == (2, "")
    printed = json.loads(out)
    assert (printed["repo"], printed["checked"]["repo"]) == (NAMED, NAMED)
    assert printed["checked"]["note"] == note
    assert not holds_user_info(server, out)


@pytest.mark.parametrize("typed", WITH_A_LOGIN)
def test_a_typed_repo_is_asked_for_and_named_by_its_host_owner_and_name(
    wired: Wire, capsys: pytest.CaptureFixture[str], typed: str
) -> None:
    """A path, and a path under `--json`, with a `--repo` that holds a login. Fails when
    the `repo` sent to knowledge.covering is not its `host/owner/name` alone, or when
    the note printed for a repository the server does not know, or the answer printed
    under `--json`, holds another part of the value."""
    note = f"{NAMED}: not checked: unknown to this server, or you cannot read it"
    server = wired(NoRepository())
    of_path = docs(capsys, "covering", FILE, "--repo", typed)
    code, out, err = docs(capsys, "covering", FILE, "--repo", typed, "--json")
    assert [b["repo"] for b in server.sent(OP)] == [NAMED, NAMED]
    assert of_path == (2, f"{note}\n", "")
    assert (code, err) == (2, "")
    printed = json.loads(out)
    assert (printed["repo"], printed["checked"]["repo"]) == (NAMED, NAMED)
    assert printed["checked"]["note"] == note
    assert not holds_user_info(server, out)


@pytest.mark.parametrize("typed", WITH_A_LOGIN)
def test_the_more_line_names_a_typed_repo_by_its_host_owner_and_name(
    wired: Wire, capsys: pytest.CaptureFixture[str], typed: str
) -> None:
    """Fails when the command the more line prints, split into the words a shell gives
    it, names the repository otherwise than by the `host/owner/name` that was sent."""
    server = covering(wired, answer(row("[a.md] A"), total=12))
    out = docs(capsys, "covering", FILE, "--repo", typed)[1]
    argv = shlex.split(out.splitlines()[-1].removeprefix("11 more: "))
    assert argv == ["loom", "docs", "covering", FILE, "--repo", NAMED, "--org", "acme",
                    "--limit", "50"]  # fmt: skip
    assert [b["repo"] for b in server.sent(OP)] == [NAMED]
    assert not holds_user_info(server, out)


# A repository whose path has more than two parts, as it is sent and printed, and a
# reference that names it and holds a login.
NESTED = "git.example/acme/platform/api"
NESTED_WITH_A_LOGIN = "https://ci:made-up@git.example/acme/platform/api.git"


@pytest.mark.parametrize("named", ["origin", "--repo"])
def test_a_repository_whose_path_has_more_than_two_parts_is_named_by_every_part(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    named: str,
) -> None:
    """A path, a path under `--json` and the more line, for a `--repo` or an origin whose
    path has more than two parts. Fails when the `repo` sent to knowledge.covering, the
    note printed for a repository the server does not know, the answer printed under
    `--json` or the command of the more line leaves a part of the path out (the server
    matches a name by its last two parts) or holds a part of the login."""
    root = tmp_path / "widgets"
    changed_checkout(root)
    if named == "origin":
        git(root, "remote", "set-url", "origin", NESTED_WITH_A_LOGIN)
    monkeypatch.chdir(root)
    typed = ("--repo", NESTED_WITH_A_LOGIN) if named == "--repo" else ()
    note = f"{NESTED}: not checked: unknown to this server, or you cannot read it"
    server = wired(NoRepository())
    of_path = docs(capsys, "covering", FILE, *typed)
    code, out, err = docs(capsys, "covering", FILE, *typed, "--json")
    assert [b["repo"] for b in server.sent(OP)] == [NESTED, NESTED]
    assert of_path == (2, f"{note}\n", "")
    assert (code, err) == (2, "")
    printed = json.loads(out)
    assert (printed["repo"], printed["checked"]["repo"]) == (NESTED, NESTED)
    assert not holds_user_info(server, out)
    server = covering(wired, answer(row("[a.md] A"), total=12))
    more = docs(capsys, "covering", FILE, "--repo", NESTED_WITH_A_LOGIN)[1].splitlines()[-1]
    argv = shlex.split(more.removeprefix("11 more: "))
    assert argv[argv.index("--repo") + 1] == NESTED
    assert not holds_user_info(server, more)


@pytest.mark.parametrize(("typed", "sent"), SENT)
@pytest.mark.parametrize("named", ["origin", "--repo"])
def test_a_repository_is_asked_for_and_named_by_a_text_both_builds_read_as_the_one_given(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    typed: str,
    sent: str | None,
    named: str,
) -> None:
    """Fails when a `--repo` or an origin written `host:path` whose path holds a `:` is
    sent to knowledge.covering as its host and path, a text the two builds that serve
    during an upgrade read as two repositories, or when the command of the more line
    names a `--repo` otherwise than as it was sent: such a value goes as read, and one
    that holds an `@` is sent nowhere and ends the command with the line that names
    what `--repo` takes."""
    root = tmp_path / "widgets"
    changed_checkout(root)
    if named == "origin":
        git(root, "remote", "set-url", "origin", typed)
    monkeypatch.chdir(root)
    given = ("--repo", typed) if named == "--repo" else ()
    server = covering(wired, answer(row("[a.md] A"), total=12))
    code, out, err = docs(capsys, "covering", FILE, *given)
    if sent is None:
        assert (code, out, err) == (2, "", NOT_NAMED_LINE) and server.bodies == {}
        return
    assert (code, err) == (0, "")
    assert [b["repo"] for b in server.sent(OP)] == [sent] and reads_alike(typed, sent)
    argv = shlex.split(out.splitlines()[-1].removeprefix("11 more: "))
    repos = [argv[i + 1] for i, word in enumerate(argv) if word == "--repo"]
    assert repos == ([sent] if given else [])


@pytest.mark.parametrize("reference", NOT_NAMED)
@pytest.mark.parametrize("named", ["origin", "--repo"])
@pytest.mark.parametrize(
    "asked", [(FILE,), (FILE, "--json"), ("--changed",)], ids=("path", "json", "changed")
)
def test_a_reference_that_names_no_host_owner_and_name_is_not_sent_or_printed(
    wired: Wire,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reference: str,
    named: str,
    asked: tuple[str, ...],
) -> None:
    """Fails when `loom docs covering`, for a `--repo` or an origin that holds `://`, an
    `@`, a `?` or a `#` and names no `host/owner/name`, sends a request, prints a part
    of the value on standard output, on standard error or under `--json`, or ends
    otherwise than with exit 2 and the line that names what `--repo` takes."""
    root = tmp_path / "widgets"
    changed_checkout(root)
    if named == "origin":
        git(root, "remote", "set-url", "origin", reference)
    monkeypatch.chdir(root)
    server = wired(NoRepository())
    typed = ("--repo", reference) if named == "--repo" else ()
    assert docs(capsys, "covering", *asked, *typed) == (2, "", NOT_NAMED_LINE)
    assert server.bodies == {}


def test_a_path_prints_the_notes_after_its_sections_and_json_prints_none(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """One path: fails when the sections of an answer that names a field the server did
    not apply and a part it could not read are printed without those two lines on
    standard error, when the line of an unknown repository drops them, when they change
    standard output, or when `--json`, which prints the answer, prints a note."""
    covering(wired, answer(row("[t.md] T")), {**answer(row("[t.md] T")), **NOTED})
    code, plain, err = docs(capsys, "covering", FILE, "--repo", "widgets")
    assert (code, err) == (0, "") and "[t.md] T" in plain
    assert docs(capsys, "covering", FILE, "--repo", "widgets") == (0, plain, NOTES)
    covering(wired, {**unknown(), **NOTED}, {**answer(), **NOTED})
    note = unknown()["checked"]["note"]
    assert docs(capsys, "covering", FILE, "--repo", "nope/widgets") == (2, f"{note}\n", NOTES)
    code, out, err = docs(capsys, "covering", FILE, "--repo", "widgets", "--json")
    assert (code, err) == (0, "") and json.loads(out) == {**answer(), **NOTED}


def test_changed_prints_the_notes_of_every_answer_once(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`--changed` over files whose answers name the same part: each line once, after
    the last line. Under `--json` the object holds each answer, so no note is printed.
    An unknown repository ends the run at its note, and the answer's notes follow it.
    Fails when a line is repeated for each file, when the notes change standard output,
    or when the exit for an unknown repository drops them."""
    root = tmp_path / "widgets"
    changed_checkout(root)
    monkeypatch.chdir(root)
    plain = {"src/a.ts": answer(row("[a.md] A")), "src/b.ts": answer(), FILE: answer()}
    noted = {
        "src/a.ts": {**plain["src/a.ts"], **NOTED},
        "src/b.ts": {**answer(), "degraded": ["zz_part", "zz_other"]},
        FILE: answer(),
    }
    wired(ByPath(plain))
    code, text, err = docs(capsys, "covering", "--changed")
    assert (code, err) == (0, "") and text.endswith("2 changed files have no covering section\n")
    wired(ByPath(noted))
    assert docs(capsys, "covering", "--changed") == (0, text, NOTES + "degraded: zz_other\n")
    wired(ByPath(noted))
    code, out, err = docs(capsys, "covering", "--changed", "--json")
    assert (code, err) == (0, "")
    assert {f["path"]: f["answer"] for f in json.loads(out)["files"]} == noted
    wired(InFlight({**unknown(), **NOTED}))
    note = unknown()["checked"]["note"]
    assert docs(capsys, "covering", "--changed") == (2, f"{note}\n", NOTES)
