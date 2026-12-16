"""The GitHub Actions template integrations/instructions-ci/loom-instructions.yml.

Two halves. The static tests read the template: pinned actions, job-level permissions,
the job conditions, the token precedence, event values through `env`, the `paths:`
filter. The scenario tests run each job's bash step as GitHub would after its checkouts:
against a bare origin (the repository GitHub holds), in a fresh clone per run, with the
plugin's real loom-instructions script, a stub `gh` (tests/unit/_gh_stub.py, which applies
`--jq` with the system jq) and a stub Loom server. The step's environment is the
template's own, `${{ }}` expressions filled with test values.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "integrations" / "instructions-ci" / "loom-instructions.yml"
README = TEMPLATE.with_name("README.md")
PLUGIN = ROOT / "integrations" / "claude-code-plugin"
GH_STUB = Path(__file__).with_name("_gh_stub.py")

TEXT = TEMPLATE.read_text()
WORKFLOW: dict[Any, Any] = yaml.safe_load(TEXT)
ON = WORKFLOW[True]  # YAML 1.1 reads the key `on` as true
JOBS = WORKFLOW["jobs"]

REPO_URL = "https://github.com/acme/app.git"
BRANCH = "loom/instructions"
NAMESPACES = "team-rules"
TOKEN_EXPR = "steps.app.outputs.token || secrets.LOOM_PR_TOKEN || github.token"
PERSON = {"name": "Dev", "email": "dev@example.com"}
BOT = {"name": "loom-instructions", "email": "loom-instructions@users.noreply.github.com"}
# git for the tests and the steps alike: no host config, as on a fresh runner.
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
AGENTS = "# App\n\nUse the Makefile.\n"

REVIEWED_NOTE = WORKFLOW["env"]["REVIEWED_NOTE"]
BOT_CLOSED_NOTE = WORKFLOW["env"]["BOT_CLOSED_NOTE"]
NOTHING_NOTE = WORKFLOW["env"]["NOTHING_NOTE"]
HANDS_OFF_NOTE = WORKFLOW["env"]["HANDS_OFF_NOTE"]


def marker(letter: str) -> str:
    """The marker of rule `letter`, a hex digit as a marker's id is."""
    assert letter in "abcdef", letter
    return f"loom:{letter * 12}.{'1' * 8}"


def rule(letter: str, words: str = "") -> str:
    """The line the plan writes for rule `letter`."""
    return f"- {words or f'Rule {letter}'} <!-- {marker(letter)} -->\n"


# --- the static template -----------------------------------------------------------------


def steps_of(job: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = JOBS[job]["steps"]
    return steps


def step_named(job: str, name: str) -> dict[str, Any]:
    return next(step for step in steps_of(job) if step.get("name") == name)


def test_actions_pinned_to_sha() -> None:
    uses = re.findall(r"^\s*(?:- )?uses: (\S+)(.*)$", TEXT, re.MULTILINE)
    assert {ref.split("@")[0] for ref, _ in uses} == {
        "actions/checkout",
        "actions/create-github-app-token",
    }
    for ref, comment in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref
        assert re.fullmatch(r" # v\d+\.\d+\.\d+", comment), (ref, comment)


def test_no_pull_request_target() -> None:
    assert "pull_request_target" not in TEXT
    assert set(ON) == {"push", "schedule", "workflow_dispatch", "pull_request"}


def test_job_level_permissions_only() -> None:
    assert WORKFLOW["permissions"] == {}
    assert {job: spec["permissions"] for job, spec in JOBS.items()} == {
        "sync": {"contents": "read"},
        "plan": {"contents": "write", "pull-requests": "write"},
        "closed": {"contents": "write", "pull-requests": "write"},
        "synchronize": {"contents": "read"},
    }


ENABLED_GATE = "vars.LOOM_INSTRUCTIONS_ENABLED == 'true' && ("


def condition(job: str) -> str:
    """`job`'s own condition on one line: its `if:` without the enabled gate around it."""
    gated = " ".join(JOBS[job].get("if", "").split())
    assert gated.startswith(ENABLED_GATE) and gated.endswith(")"), (job, gated)
    return gated[len(ENABLED_GATE) : -1]


def test_every_job_waits_until_the_repository_turns_it_on() -> None:
    """A repository that copies the template runs no job, so makes no Loom call, push, PR or
    comment, until its variable LOOM_INSTRUCTIONS_ENABLED is `true`. The gate's parentheses
    hold the job's whole condition: in `gate && (a) || (b)`, `b` would run without it."""
    for job in JOBS:
        depth = 0
        for char in condition(job):
            depth += {"(": 1, ")": -1}.get(char, 0)
            assert depth >= 0, f"{job}: a `)` closes the gate's parentheses early"
        assert depth == 0, job


def test_plan_runs_on_default_branch_only() -> None:
    """A run dispatched on another branch would start the rules branch there."""
    assert condition("plan") == (
        "github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && "
        "github.ref_name == github.event.repository.default_branch)"
    )


def test_jobs_ignore_fork_pull_requests() -> None:
    same_repository = "github.event.pull_request.head.repo.full_name == github.repository"
    for job in ("closed", "synchronize"):
        assert same_repository in condition(job), job
    assert "github.event.pull_request.head.ref == 'loom/instructions'" in condition("synchronize")


def test_closed_job_starts_only_for_a_close_it_records() -> None:
    """Every close of a rules PR. Another branch's PR only when a person closed it unmerged
    into the default branch: a merge, an app's close or another base would only exit, and a
    release branch that lacks a rule the default branch holds would decline it."""
    assert condition("closed") == (
        "github.event_name == 'pull_request' && github.event.action == 'closed' && "
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "(github.event.pull_request.head.ref == 'loom/instructions' || "
        "(github.event.pull_request.merged == false && github.event.sender.type == 'User' && "
        "github.event.pull_request.base.ref == github.event.repository.default_branch))"
    )


def test_event_values_through_env() -> None:
    for job in JOBS:
        for step in steps_of(job):
            assert "${{" not in step.get("run", ""), (job, step.get("name"))


def pathspec_globs() -> list[str]:
    """The plugin's PATHSPECS (lib/instructions.mjs) without their `:(glob)` magic."""
    source = (PLUGIN / "lib" / "instructions.mjs").read_text()
    block = re.search(r"export const PATHSPECS = \[(.*?)\];", source, re.DOTALL)
    assert block
    return [spec.removeprefix(":(glob)") for spec in re.findall(r'"([^"]+)"', block.group(1))]


def test_paths_filter_matches_pathspecs() -> None:
    globs = pathspec_globs()
    assert ON["pull_request"]["paths"] == globs
    assert ON["push"]["paths"] == [*globs, ".github/workflows/loom-instructions.yml"]
    assert ON["pull_request"]["types"] == ["closed", "synchronize"]


def test_token_precedence_app_then_pat_then_github_token() -> None:
    token = f"${{{{ {TOKEN_EXPR} }}}}"
    for job, script_step in (("plan", "guarded-plan"), ("closed", "closed")):
        names = [step.get("name") for step in steps_of(job)]
        assert names.index("app-token") < names.index("checkout"), job
        app = step_named(job, "app-token")
        assert app["id"] == "app"
        assert app["if"] == "vars.LOOM_APP_CLIENT_ID != ''"
        assert app["uses"].startswith("actions/create-github-app-token@")
        assert app["with"] == {
            "client-id": "${{ vars.LOOM_APP_CLIENT_ID }}",
            "private-key": "${{ secrets.LOOM_APP_PRIVATE_KEY }}",
            "permission-contents": "write",
            "permission-pull-requests": "write",
        }
        assert step_named(job, "checkout")["with"]["token"] == token
        assert step_named(job, script_step)["env"] == {
            "GH_TOKEN": token,
            "LOOM_APP_SLUG": "${{ steps.app.outputs.app-slug }}",
        }
    assert "GH_TOKEN" not in WORKFLOW["env"]
    for job, spec in JOBS.items():
        assert "GH_TOKEN" not in spec.get("env", {}), job
    for job in ("sync", "synchronize"):
        assert all(
            "create-github-app-token" not in step.get("uses", "") for step in steps_of(job)
        ), job


def test_checkouts() -> None:
    """Full history without every blob where a review reads it; Loom's plugin at LOOM_REF."""
    for job in ("plan", "closed", "synchronize"):
        settings = step_named(job, "checkout")["with"]
        assert (settings["fetch-depth"], settings["filter"]) == (0, "blob:none"), job
    assert (
        step_named("closed", "checkout")["with"]["ref"]
        == "${{ github.event.pull_request.base.ref }}"
    )
    for job in JOBS:
        loom = step_named(job, "checkout-loom")["with"]
        assert loom == {
            "repository": "${{ env.LOOM_REPO }}",
            "ref": "${{ env.LOOM_REF }}",
            "path": ".loom",
            "sparse-checkout": "integrations/claude-code-plugin",
            "persist-credentials": False,
        }
    assert (
        WORKFLOW["env"]["LI"] == ".loom/integrations/claude-code-plugin/bin/loom-instructions.mjs"
    )


def logical_lines(script: str) -> list[str]:
    """`script`'s commands with backslash continuations joined."""
    return script.replace("\\\n", " ").splitlines()


def unquoted(line: str) -> str:
    """`line` without its quoted strings, so a `|` inside a jq filter is not a pipe."""
    return re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "", line)


def test_marker_checks_in_gh_jq() -> None:
    scripts = [step["run"] for job in JOBS for step in steps_of(job) if "run" in step]
    commands = [line.strip() for script in scripts for line in logical_lines(script)]
    reads = [line for line in commands if "--json comments" in line]
    assert len(reads) == 3, reads
    for line in reads:
        assert re.fullmatch(
            r'seen=\$\(gh pr view "\$\w+" --json comments --jq "\$(CLOSE_SEEN|HANDS_OFF_SEEN)"\)',
            line,
        )
    for line in commands:
        if re.search(r"(^|[$(\s])gh ", line):
            assert "|" not in unquoted(line), line


def test_require_pin_refuses_a_moving_ref(tmp_path: Path) -> None:
    script = step_named("plan", "require-pin")["run"]
    for ref, code in (("", 2), ("v1.2.3", 2), ("ab" * 20, 0)):
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
            env={"PATH": os.environ["PATH"], "LOOM_REF": ref},
            capture_output=True,
            text=True,
            cwd=tmp_path,
        )
        assert result.returncode == code, (ref, result.stdout)
    assert {step_named(job, "require-pin")["run"] for job in JOBS} == {script}


# --- the stub Loom server ------------------------------------------------------------------


class StubLoom:
    """The Loom server the plugin's script talks to. A plan adds, at the end of the target,
    each of `rules` that no sent file holds and no review declined; a sync answers
    `unmatched`; `failing_syncs` syncs answer HTTP 500 first. Every call is kept."""

    def __init__(self) -> None:
        self.url = ""
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rules: list[str] = []  # letters
        self.served_days = 3
        self.unmatched = 0
        self.failing_syncs = 0
        self.declined: set[str] = set()
        self.on_plan: Callable[[], None] | None = None

    def answer(self, op: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.calls.append((op, body))
        if op == "memory.instructions_plan":
            if self.on_plan:
                self.on_plan()
            return 200, self.plan(body)
        if op != "memory.instructions_sync":
            return 404, {}
        if self.failing_syncs:
            self.failing_syncs -= 1
            return 500, {"detail": "unavailable"}
        self.declined.update(entry["marker"] for entry in body.get("declined", []))
        return 200, {
            "reason": "",
            "present": len(body.get("markers", [])),
            "unmatched": self.unmatched,
        }

    def plan(self, body: dict[str, Any]) -> dict[str, Any]:
        target = body["target_path"]
        sent = {file["path"]: file["text"] for file in body["files"]}
        text = sent.get(target, "")
        held = "".join(sent.values())
        letters = [
            x
            for x in self.rules
            if f"<!-- {marker(x)} -->" not in held and marker(x) not in self.declined
        ]
        lines = [rule(x).rstrip("\n") for x in letters]
        answer: dict[str, Any] = {
            "repo": body["repo"],
            "target_path": target,
            "base_sha256": hashlib.sha256(text.encode()).hexdigest() if target in sent else "",
            "scanned": {"namespaces": body["namespaces"]},
        }
        if not lines:
            return {**answer, "reason": "all_stated", "edits": [], "new_text": None}
        assert text == "" or text.endswith("\n"), "the stub appends to a text that ends a line"
        added = [
            {"marker": marker(x), "text": f"Rule {x}", "served_days": self.served_days}
            for x in letters
        ]
        edits = [{"op": "insert", "line": len(text.splitlines()) + 1, "lines": lines}]
        new_text = text + "".join(f"{line}\n" for line in lines)
        return {**answer, "reason": "", "edits": edits, "new_text": new_text, "added": added}

    def syncs(self) -> list[dict[str, Any]]:
        """The bodies of every memory.instructions_sync call, each sent with LOOM_NAMESPACES."""
        bodies = [body for op, body in self.calls if op == "memory.instructions_sync"]
        for body in bodies:
            assert (body["namespaces"], body["include_taken_up"]) == ([NAMESPACES], False), body
        return bodies

    def reviews(self) -> list[tuple[list[str], list[str]]]:
        """(declined, kept) markers of each review's sync, sorted."""
        return [
            (
                sorted(e["marker"] for e in body["declined"]),
                sorted(e["marker"] for e in body["kept"]),
            )
            for body in self.syncs()
            if "markers" not in body
        ]


@dataclass
class Run:
    code: int
    output: str


@dataclass
class Link:
    """A symbolic link to commit, pointing at `target`."""

    target: str


def git(cwd: Path, *args: str, author: dict[str, str] = PERSON, check: bool = True) -> str:
    """git's output, run as `author` (also the committer); fails the test with git's
    message unless `check` is false."""
    env = {
        "PATH": os.environ["PATH"],
        **GIT_ENV,
        "GIT_AUTHOR_NAME": author["name"],
        "GIT_AUTHOR_EMAIL": author["email"],
        "GIT_COMMITTER_NAME": author["name"],
        "GIT_COMMITTER_EMAIL": author["email"],
    }
    result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert result.returncode == 0 or not check, f"git {' '.join(args)}: {result.stderr}"
    return result.stdout.strip()


EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")


def fill(value: str, values: dict[str, str]) -> str:
    """`value` with each `${{ expression }}` replaced by its test value; a KeyError names
    an expression the test gives no value."""
    return EXPRESSION.sub(lambda match: values[match.group(1)], value)


class Lab:
    """GitHub for one repository, acme/app: a bare origin, a person's clone (`dev`), the stub
    gh's pull requests, and a fresh runner checkout for every job run."""

    def __init__(self, root: Path, loom: StubLoom) -> None:
        self.root = root
        self.loom = loom
        self.origin = root / "origin.git"
        self.dev = root / "dev"
        self.bin = root / "bin"
        self.temp = root / "temp"
        self.gh_state = root / "gh.json"
        self.runs = 0
        self.bin.mkdir()
        self.temp.mkdir()
        gh = self.bin / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -S "{GH_STUB}" "$@"\n')
        gh.chmod(0o755)
        self.write_gh(
            {"origin": str(self.origin), "viewer": "loom-bot", "fail": [], "prs": [], "calls": []}
        )
        git(root, "init", "--quiet", "--bare", "--initial-branch=main", str(self.origin))
        git(root, "init", "--quiet", "--initial-branch=main", str(self.dev))
        git(self.dev, "remote", "add", "origin", str(self.origin))
        self.commit({"README.md": "# App\n"})  # the first commit, on main

    # --- the stub gh's state

    def read_gh(self) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(self.gh_state.read_text())
        return state

    def write_gh(self, state: dict[str, Any]) -> None:
        self.gh_state.write_text(json.dumps(state, indent=1))

    def pr(self, number: int) -> dict[str, Any]:
        return next(pr for pr in self.read_gh()["prs"] if pr["number"] == number)

    def add_pr(
        self,
        *,
        head: str = BRANCH,
        cross: bool = False,
        comments: tuple[tuple[str | None, str], ...] = (),
    ) -> int:
        """An open pull request from `head` (a fork's branch when `cross`); its number."""
        state = self.read_gh()
        number = max((pr["number"] for pr in state["prs"]), default=0) + 1
        tip = self.tip("main") if cross else self.tip(head)
        if not cross:
            git(self.origin, "update-ref", f"refs/pull/{number}/head", tip)
        pr = {"number": number, "headRefName": head, "isCrossRepository": cross, "state": "OPEN"}
        pr |= {"headRefOid": tip, "mergedAt": None, "title": "Rules", "body": "", "closer": None}
        pr["comments"] = [{"author": author, "body": body} for author, body in comments]
        state["prs"].append(pr)
        self.write_gh(state)
        return number

    def close_pr(self, number: int, *, by: str = "User", merged: bool = False) -> None:
        """Close (or merge) pull request `number`; `by` is the closer's type."""
        state = self.read_gh()
        pr = next(pr for pr in state["prs"] if pr["number"] == number)
        pr |= {"state": "MERGED" if merged else "CLOSED", "closer": by}
        pr["mergedAt"] = "2000-01-01T00:00:00Z" if merged else None
        self.write_gh(state)

    def follow_pr_heads(self) -> None:
        """What GitHub does after a push: an open pull request's head follows its branch."""
        state = self.read_gh()
        for pr in state["prs"]:
            tip = self.tip(pr["headRefName"])
            if pr["state"] == "OPEN" and not pr["isCrossRepository"] and tip:
                pr["headRefOid"] = tip
                git(self.origin, "update-ref", f"refs/pull/{pr['number']}/head", tip)
        self.write_gh(state)

    def gh_calls(self, *words: str) -> list[list[str]]:
        calls: list[list[str]] = self.read_gh()["calls"]
        return [call for call in calls if call[: len(words)] == list(words)]

    def comments(self, number: int) -> list[str]:
        return [comment["body"] for comment in self.pr(number)["comments"]]

    # --- git

    def tip(self, branch: str) -> str:
        """The commit `branch` names in the origin, "" for no branch."""
        return git(
            self.origin, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False
        )

    def show(self, rev: str) -> str:
        return git(self.origin, "show", rev)

    def checkout_dev(self, branch: str) -> None:
        """The person's clone on `branch` as the origin holds it (from main when it is new)."""
        git(self.dev, "fetch", "--quiet", "--prune", "origin")
        source = branch if self.tip(branch) else "main"
        git(self.dev, "checkout", "--quiet", "-B", branch, f"origin/{source}")

    def write(self, files: dict[str, str | Link | None]) -> None:
        for rel, content in files.items():
            path = self.dev / rel
            if path.is_symlink() or path.exists():
                path.unlink()
            if isinstance(content, Link):
                path.symlink_to(content.target)
            elif content is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)

    def commit(
        self,
        files: dict[str, str | Link | None],
        *,
        branch: str = "main",
        author: dict[str, str] = PERSON,
    ) -> str:
        """Commit `files` (None deletes one) on `branch` as `author`, and push it."""
        if self.tip("main"):
            self.checkout_dev(branch)
        self.write(files)
        git(self.dev, "add", "-A")
        message = ["-m", "change"]
        if author == BOT:  # what the workflow commits
            message = [
                "-m",
                "Rules from Loom for AGENTS.md",
                "-m",
                f"Loom-Instructions: plan {self.tip('main')}",
            ]
        git(self.dev, "commit", "--quiet", *message, author=author)
        git(self.dev, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
        self.follow_pr_heads()
        return git(self.dev, "rev-parse", "HEAD")

    def loom_pr(self, files: dict[str, str | Link | None]) -> int:
        """A rules PR as the workflow opens it: one Loom commit on loom/instructions."""
        self.commit(files, branch=BRANCH, author=BOT)
        return self.add_pr()

    # --- a job run

    def checkout_runner(self) -> Path:
        """What the job's two checkouts leave: the repository at its default branch with
        every branch fetched, its remote named as on GitHub, and Loom's plugin in .loom."""
        self.runs += 1
        runner = self.root / f"runner-{self.runs}"
        git(self.root, "clone", "--quiet", "--branch", "main", str(self.origin), str(runner))
        git(runner, "remote", "set-url", "origin", REPO_URL)
        git(runner, "config", f"url.{self.origin}.insteadOf", REPO_URL)
        (runner / ".loom" / "integrations").mkdir(parents=True)
        (runner / ".loom" / "integrations" / "claude-code-plugin").symlink_to(PLUGIN)
        return runner

    def values(self, event: dict[str, str], namespaces: str, app_slug: str) -> dict[str, str]:
        return {
            "vars.LOOM_BASE_URL": self.loom.url,
            "vars.LOOM_ORG": "acme",
            "vars.LOOM_NAMESPACES": namespaces,
            "vars.LOOM_TARGET": "",
            "secrets.LOOM_API_KEY": "loom-ci-test-token",
            TOKEN_EXPR: "gh-test-token",
            "steps.app.outputs.app-slug": app_slug,
            **event,
        }

    def run(
        self, job: str, event: dict[str, str], *, namespaces: str = NAMESPACES, app_slug: str = ""
    ) -> Run:
        """Run the last step of `job` (its bash) with the template's environment."""
        spec = JOBS[job]
        step = spec["steps"][-1]
        values = self.values(event, namespaces, app_slug)
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.temp),
            "TMPDIR": str(self.temp),
            "RUNNER_TEMP": str(self.temp),
            "GH_STUB_STATE": str(self.gh_state),
            **GIT_ENV,
        }
        for scope in (WORKFLOW["env"], spec.get("env", {}), step.get("env", {})):
            env.update({name: fill(str(value), values) for name, value in scope.items()})
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            cwd=self.checkout_runner(),
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.follow_pr_heads()
        return Run(result.returncode, result.stdout + result.stderr)

    def plan(self, **options: str) -> Run:
        return self.run("plan", {}, **options)

    def closed(self, number: int, **options: str) -> Run:
        pr = self.pr(number)
        event = {
            "github.event.number": str(number),
            "github.event.pull_request.head.sha": pr["headRefOid"],
            "github.event.pull_request.head.ref": pr["headRefName"],
            "github.event.pull_request.base.ref": "main",
            "github.event.pull_request.merged": "true" if pr["state"] == "MERGED" else "false",
            "github.event.sender.type": pr["closer"],
        }
        return self.run("closed", event, **options)

    def synchronize(self, before: str, after: str) -> Run:
        event = {
            "github.event.before": before,
            "github.event.after": after,
            "github.event.pull_request.base.ref": "main",
        }
        return self.run("synchronize", event)


@pytest.fixture
def loom() -> Iterator[StubLoom]:
    stub = StubLoom()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            status, out = stub.answer(self.path.rsplit("/", 1)[-1], json.loads(raw or b"{}"))
            data = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:  # quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    stub.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield stub
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def lab(tmp_path: Path, loom: StubLoom) -> Lab:
    for tool in ("git", "node", "jq", "bash"):
        assert shutil.which(tool), f"{tool} is not on PATH; the workflow's steps run it"
    return Lab(tmp_path, loom)


def assert_ok(run: Run) -> None:
    assert run.code == 0, run.output


def option(call: list[str], name: str) -> str:
    """The value of option `name` in a recorded gh call."""
    return call[call.index(name) + 1]


# --- the weekly plan ---------------------------------------------------------------------


def test_new_file_opens_pr(lab: Lab) -> None:
    lab.loom.rules = ["a"]
    run = lab.plan()
    assert_ok(run)
    assert lab.show(f"{BRANCH}:AGENTS.md") == rule("a").rstrip("\n")
    [create] = lab.gh_calls("pr", "create")
    assert option(create, "--title") == "Rules from Loom for AGENTS.md"
    body = lab.pr(1)["body"]
    assert f"`{marker('a')}`" in body and "served on 3 of the last 14 days" in body
    assert "Memories search" in body
    parent = git(lab.origin, "rev-parse", f"{BRANCH}^")
    assert parent == lab.tip("main"), "the branch starts at the default branch"


def test_pr_title_names_target(lab: Lab) -> None:
    lab.commit({"CLAUDE.md": "# Rules\n"})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    [create] = lab.gh_calls("pr", "create")
    assert option(create, "--title") == "Rules from Loom for CLAUDE.md"
    assert git(lab.origin, "log", "-1", "--format=%s%n%b%n%ae%n%ce", BRANCH).split("\n") == [
        "Rules from Loom for CLAUDE.md",
        f"Loom-Instructions: plan {lab.tip('main')}",
        "",
        BOT["email"],
        BOT["email"],
    ]
    assert lab.show(f"{BRANCH}:CLAUDE.md") == "# Rules\n" + rule("a").rstrip("\n")


def test_symlinked_claude_md_stays_link(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS, "CLAUDE.md": Link("AGENTS.md")})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    assert git(lab.origin, "diff", "--name-only", "main", BRANCH) == "AGENTS.md"
    assert git(lab.origin, "ls-tree", BRANCH, "CLAUDE.md").split()[0] == "120000"
    [create] = lab.gh_calls("pr", "create")
    assert option(create, "--title") == "Rules from Loom for AGENTS.md"


def test_unchanged_plan_does_not_push(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    opened = lab.tip(BRANCH)

    assert_ok(lab.plan())  # the same plan and body: nothing at all
    assert lab.tip(BRANCH) == opened
    assert lab.gh_calls("pr", "edit") == []

    lab.loom.served_days = 5  # the same lines, a new body: a quiet body edit
    assert_ok(lab.plan())
    assert lab.tip(BRANCH) == opened
    assert len(lab.gh_calls("pr", "edit")) == 1
    assert "served on 5 of the last 14 days" in lab.pr(1)["body"]
    assert len(lab.gh_calls("pr", "create")) == 1


def test_plan_pushes_when_base_target_changed(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    opened = lab.tip(BRANCH)
    main = lab.commit({"AGENTS.md": AGENTS + "Run the tests.\n"})
    assert_ok(lab.plan())
    assert lab.tip(BRANCH) != opened
    assert git(lab.origin, "rev-parse", f"{BRANCH}^") == main
    assert lab.show(f"{BRANCH}:AGENTS.md") == AGENTS + "Run the tests.\n" + rule("a").rstrip("\n")
    assert len(lab.gh_calls("pr", "edit")) == 1


def test_stale_branch_after_squash_is_replaced(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    first = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    main = lab.commit({"AGENTS.md": AGENTS + rule("a")})  # the squash merge
    lab.close_pr(first, merged=True)
    lab.loom.rules = ["a", "b"]
    assert_ok(lab.plan())
    assert lab.loom.reviews() == []
    assert git(lab.origin, "rev-parse", f"{BRANCH}^") == main
    assert lab.show(f"{BRANCH}:AGENTS.md") == (AGENTS + rule("a") + rule("b")).rstrip("\n")
    assert lab.pr(2)["state"] == "OPEN"


def test_bot_close_declines_nothing(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    lab.commit({"AGENTS.md": AGENTS + rule("a")})  # the rule reached the default branch another way
    assert_ok(lab.plan())
    assert lab.pr(1)["state"] == "CLOSED"
    assert lab.comments(1) == [NOTHING_NOTE]
    assert lab.tip(BRANCH) == ""
    # A closer's own token (a PAT or an App) starts the closed job: the marker stops it.
    lab.close_pr(1, by="User")
    assert_ok(lab.closed(1))
    assert lab.loom.reviews() == []
    assert lab.comments(1) == [NOTHING_NOTE]


def test_fork_pr_named_loom_instructions_ignored(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    fork_open = lab.add_pr(cross=True)
    fork_closed = lab.add_pr(cross=True)
    lab.close_pr(fork_closed, by="User")
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    assert lab.comments(fork_open) == lab.comments(fork_closed) == []
    assert lab.loom.reviews() == []
    assert lab.gh_calls("pr", "edit") == []
    assert lab.gh_calls("api", "graphql") == []
    assert lab.pr(3)["headRefName"] == BRANCH


def test_branch_ending_in_rules_branch_name_is_another_branch(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    other = lab.commit({"NOTES.md": "mine\n"}, branch=f"dev/{BRANCH}")
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    assert lab.show(f"{BRANCH}:AGENTS.md") == (AGENTS + rule("a")).rstrip("\n")
    assert lab.tip(f"dev/{BRANCH}") == other
    assert len(lab.gh_calls("pr", "create")) == 1


# --- a person on the rules branch -----------------------------------------------------------


def test_person_commit_hands_off(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a", "b"]
    assert_ok(lab.plan())
    edited = lab.commit({"AGENTS.md": AGENTS + rule("b")}, branch=BRANCH)  # drops rule a
    for _ in range(2):
        assert_ok(lab.plan())
    assert lab.tip(BRANCH) == edited
    assert lab.comments(1) == [HANDS_OFF_NOTE], "one hands-off comment"
    assert lab.loom.reviews() == [([marker("a")], [])], "reviewed once, with the comment"
    assert lab.gh_calls("pr", "edit") == []


def test_lease_protects_person(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    pushed: list[str] = []
    lab.loom.on_plan = lambda: pushed.append(lab.commit({"NOTES.md": "mine\n"}, branch=BRANCH))
    lab.loom.rules = ["a", "b"]
    run = lab.plan()  # the person pushes while the plan runs
    assert run.code != 0
    assert lab.tip(BRANCH) == pushed[0]
    assert lab.gh_calls("pr", "edit") == []
    lab.loom.on_plan = None
    assert_ok(lab.plan())
    assert lab.tip(BRANCH) == pushed[0]
    assert lab.comments(1) == [HANDS_OFF_NOTE]


def test_update_branch_merge_not_foreign(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    before = lab.tip(BRANCH)
    lab.commit({"README.md": "# App, renamed\n"})
    lab.checkout_dev(BRANCH)
    git(lab.dev, "merge", "--quiet", "--no-edit", "origin/main")  # "Update branch"
    git(lab.dev, "push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}")
    lab.follow_pr_heads()
    assert_ok(lab.synchronize(before, lab.tip(BRANCH)))
    assert_ok(lab.plan())
    assert lab.comments(1) == []
    assert lab.loom.reviews() == []


def test_conflict_resolution_merge_is_foreign(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    lab.commit({"AGENTS.md": AGENTS + "Run the tests.\n"})  # the same place: a conflict
    lab.checkout_dev(BRANCH)
    git(lab.dev, "merge", "--quiet", "origin/main", check=False)
    assert git(lab.dev, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", check=False), (
        "the merge conflicts"
    )
    lab.write({"AGENTS.md": AGENTS + "Run the tests.\n" + rule("a")})
    git(lab.dev, "add", "AGENTS.md")
    git(lab.dev, "commit", "--quiet", "--no-edit")
    git(lab.dev, "push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}")
    lab.follow_pr_heads()
    resolved = lab.tip(BRANCH)
    assert_ok(lab.plan())
    assert lab.tip(BRANCH) == resolved
    assert lab.comments(1) == [HANDS_OFF_NOTE]


def test_person_rebase_of_bot_commit_is_foreign(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    lab.commit({"README.md": "# App, renamed\n"})
    lab.checkout_dev(BRANCH)
    git(lab.dev, "rebase", "--quiet", "origin/main")  # the person commits the bot's change anew
    git(lab.dev, "push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{BRANCH}")
    lab.follow_pr_heads()
    rebased = lab.tip(BRANCH)
    assert_ok(lab.plan())
    assert lab.tip(BRANCH) == rebased
    assert lab.comments(1) == [HANDS_OFF_NOTE]


def test_unrelated_branch_history_stops_plan(lab: Lab) -> None:
    """A person's branch with no history in common with the default branch stops the plan:
    git cannot tell whose commits it holds, so nothing is pushed over it."""
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    git(lab.dev, "checkout", "--quiet", "--orphan", "replacement")
    lab.write({"AGENTS.md": "# Mine\n"})
    git(lab.dev, "add", "-A")
    git(lab.dev, "commit", "--quiet", "-m", "start over")
    git(lab.dev, "push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{BRANCH}")
    lab.follow_pr_heads()
    replaced = lab.tip(BRANCH)
    lab.loom.rules = ["a", "b"]
    run = lab.plan()
    assert run.code == 1, run.output
    assert lab.tip(BRANCH) == replaced
    assert lab.gh_calls("pr", "edit") == []


def test_reword_in_pr_not_declined(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a", "b"]
    assert_ok(lab.plan())
    before = lab.tip(BRANCH)
    after = lab.commit(
        {"AGENTS.md": AGENTS + rule("a", "Always run make check")}, branch=BRANCH
    )  # b dropped
    assert_ok(lab.synchronize(before, after))
    assert lab.loom.reviews() == [([marker("b")], [])], "the reworded line keeps its marker"


def test_synchronize_skips_bot_force_push(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    before = lab.tip(BRANCH)
    lab.loom.rules = ["b"]
    assert_ok(lab.plan())  # the workflow's own force push drops rule a
    after = lab.tip(BRANCH)
    assert after != before
    assert_ok(lab.synchronize(before, after))
    assert lab.loom.reviews() == []


# --- a closed rules PR ---------------------------------------------------------------------


def test_close_declines_added_only(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a") + rule("b")})
    lab.commit({"AGENTS.md": AGENTS + rule("b")})  # b reached the default branch another way
    lab.close_pr(number, by="User")
    assert_ok(lab.closed(number))
    assert lab.loom.reviews() == [([marker("a")], [])]
    assert lab.comments(number) == [REVIEWED_NOTE]
    assert lab.tip(BRANCH) == ""


def test_close_keeps_removed_lines(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS + rule("e")})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})  # removes e, adds a
    lab.close_pr(number, by="User")
    assert_ok(lab.closed(number))
    assert lab.loom.reviews() == [([marker("a")], [marker("e")])]


def test_merged_pr_deletes_branch(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    lab.commit({"AGENTS.md": AGENTS + rule("a")})
    lab.close_pr(number, by="User", merged=True)
    assert_ok(lab.closed(number))
    assert lab.loom.syncs() == []
    assert lab.comments(number) == []
    assert lab.tip(BRANCH) == ""


def test_bot_close_by_stale_app_declines_nothing(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    lab.close_pr(number, by="Bot")
    assert_ok(lab.closed(number))
    assert lab.loom.syncs() == []
    assert lab.comments(number) == [BOT_CLOSED_NOTE]
    assert lab.tip(BRANCH) == ""
    # A person's own rules PR closed by an app starts no job: the job's if
    # (test_closed_job_starts_only_for_a_close_it_records).


def test_forged_reviewed_comment_ignored(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    forged = (("mallory", BOT_CLOSED_NOTE), ("mallory", REVIEWED_NOTE))
    lab.commit({"AGENTS.md": AGENTS + rule("a")}, branch=BRANCH, author=BOT)
    first = lab.add_pr(comments=forged)
    lab.close_pr(first, by="User")
    assert_ok(lab.closed(first))  # the closed job reviews
    assert lab.comments(first)[-1] == REVIEWED_NOTE and len(lab.comments(first)) == 3

    lab.commit({"AGENTS.md": AGENTS + rule("b")}, branch=BRANCH, author=BOT)
    second = lab.add_pr(comments=forged)
    lab.close_pr(second, by="User")  # no closed job ran for this one
    git(lab.origin, "update-ref", "-d", f"refs/heads/{BRANCH}")
    lab.commit({"AGENTS.md": AGENTS + rule("c")}, branch=BRANCH, author=BOT)
    lab.commit({"NOTES.md": "mine\n"}, branch=BRANCH)
    third = lab.add_pr(comments=(("mallory", HANDS_OFF_NOTE),))
    assert_ok(lab.plan())  # the weekly fallback reviews, and the forged hands-off is ignored
    assert lab.comments(second)[-1] == REVIEWED_NOTE and len(lab.comments(second)) == 3
    assert lab.comments(third)[-1] == HANDS_OFF_NOTE and len(lab.comments(third)) == 2
    assert lab.loom.reviews() == [([marker("a")], []), ([marker("b")], [])]


def test_comment_read_failure_stops_step(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    tip = lab.tip(BRANCH)
    lab.close_pr(number, by="User")
    state = lab.read_gh()
    state["fail"] = [["pr", "view", "comments"]]
    lab.write_gh(state)
    lab.loom.rules = ["b"]
    for run in (lab.closed(number), lab.plan()):
        assert run.code != 0, run.output
    assert lab.loom.syncs() == []
    assert lab.comments(number) == []
    assert lab.tip(BRANCH) == tip
    assert lab.gh_calls("pr", "create") == []


def test_review_without_namespaces_keeps_branch(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    lab.close_pr(number, by="User")
    run = lab.closed(number, namespaces="")
    assert run.code == 2, run.output
    assert "no namespace to read rules from" in run.output
    assert lab.tip(BRANCH)
    assert lab.comments(number) == []
    assert lab.loom.calls == []


def test_local_branch_close_declines(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS + rule("e")})
    lab.commit(
        {"AGENTS.md": AGENTS + rule("a")}, branch="rules-from-dev"
    )  # the skill's branch, a person's commit
    number = lab.add_pr(head="rules-from-dev")
    lab.close_pr(number, by="User")
    assert_ok(lab.closed(number))
    assert lab.loom.reviews() == [([marker("a")], [])], "declines only: the removed e is not kept"
    assert lab.tip("rules-from-dev")
    assert lab.comments(number) == []


def test_local_branch_close_personal_namespace_left_to_skill(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    lab.commit({"AGENTS.md": AGENTS + rule("d")}, branch="rules-from-dev")
    number = lab.add_pr(head="rules-from-dev")
    lab.close_pr(number, by="User")
    lab.loom.unmatched = 1  # the marker belongs to a namespace outside LOOM_NAMESPACES
    run = lab.closed(number)
    assert_ok(run)
    assert "1 declined, 0 kept, 1 unmatched" in run.output
    assert lab.loom.reviews() == [([marker("d")], [])]
    assert "tell the agent you closed it" in README.read_text()


# --- a close no job reviewed -----------------------------------------------------------------


def test_conflicted_close_reviewed_by_next_plan(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    lab.close_pr(number, by="User")  # GitHub ran no closed job
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    assert lab.loom.reviews() == [([marker("a")], [])]
    assert lab.comments(number) == [REVIEWED_NOTE]
    assert lab.tip(BRANCH) == "", "the declined rule leaves nothing to propose"
    assert lab.gh_calls("pr", "create") == []


def test_closed_conflicted_branch_deleted_reviewed_by_next_plan(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    lab.close_pr(number, by="User")
    git(lab.origin, "update-ref", "-d", f"refs/heads/{BRANCH}")  # deleted from the PR page
    for _ in range(2):
        assert_ok(lab.plan())
    assert lab.loom.reviews() == [([marker("a")], [])], "reviewed once"
    assert lab.comments(number) == [REVIEWED_NOTE]


def test_failed_closed_job_reviewed_by_next_plan(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    lab.close_pr(number, by="User")
    lab.loom.failing_syncs = 1
    run = lab.closed(number)
    assert run.code == 1, run.output
    assert lab.tip(BRANCH), "the branch stays for the next run"
    assert lab.comments(number) == []
    assert_ok(lab.plan())
    assert lab.loom.reviews() == [([marker("a")], [])] * 2, "the first answered HTTP 500"
    assert lab.comments(number) == [REVIEWED_NOTE]
    assert lab.tip(BRANCH) == ""


def test_fallback_bot_close_declines_nothing(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS})
    first = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    lab.close_pr(first, by="Bot")  # a stale bot; no closed job ran
    lab.loom.rules = ["a"]
    assert_ok(lab.plan())
    assert lab.loom.reviews() == []
    assert lab.comments(first) == [BOT_CLOSED_NOTE]
    assert lab.pr(2)["state"] == "OPEN", "a fresh PR with the same rule"
    assert_ok(lab.plan())
    assert len(lab.gh_calls("api", "graphql")) == 1, "the bot close is looked at once"
    lab.close_pr(2, by="User")
    assert_ok(lab.plan())
    assert lab.loom.reviews() == [([marker("a")], [])]
    assert lab.comments(2) == [REVIEWED_NOTE]


def close_seen(comments: list[dict[str, Any]], slug: str | None) -> bool:
    """CLOSE_SEEN through jq, as gh runs it, with LOOM_APP_SLUG set to `slug` (None: unset)."""
    env = {"PATH": os.environ["PATH"]} | ({} if slug is None else {"LOOM_APP_SLUG": slug})
    result = subprocess.run(
        ["jq", "-r", WORKFLOW["env"]["CLOSE_SEEN"]],
        input=json.dumps({"comments": comments}),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip() == "true"


def test_app_bot_markers_trusted(lab: Lab) -> None:
    def by(login: str | None, mine: bool = False) -> list[dict[str, Any]]:
        author = {"login": login} if login else None
        return [{"author": author, "body": REVIEWED_NOTE, "viewerDidAuthor": mine}]

    assert close_seen(by("loom-rules"), "loom-rules")
    assert not close_seen(by("loom-rules"), "")
    assert not close_seen(by("loom-rules"), None)
    assert not close_seen(by("other-app"), "loom-rules")
    assert not close_seen(by(None), "")
    assert not close_seen(by(None), None)
    assert close_seen(by("github-actions"), None)
    assert close_seen(by("someone", mine=True), "")
    assert not close_seen(by("mallory"), "loom-rules")

    lab.commit({"AGENTS.md": AGENTS})
    number = lab.loom_pr({"AGENTS.md": AGENTS + rule("a")})
    lab.close_pr(number, by="User")
    state = lab.read_gh()
    state["viewer"] = "installation"  # viewerDidAuthor answers false for the App's comments
    state["prs"][0]["comments"] = [{"author": "loom-rules", "body": REVIEWED_NOTE}]
    lab.write_gh(state)
    assert_ok(lab.plan(app_slug="loom-rules"))
    assert lab.loom.reviews() == []
    assert_ok(lab.plan(app_slug=""))
    assert lab.loom.reviews() == [([marker("a")], [])]


# --- the sync on the default branch ----------------------------------------------------------


def test_sync_job_succeeds_with_markers(lab: Lab) -> None:
    lab.commit({"AGENTS.md": AGENTS + rule("a"), "sub/AGENTS.md": rule("b")})
    run = lab.run("sync", {})
    assert_ok(run)
    [body] = lab.loom.syncs()
    assert body["commit"] == lab.tip("main")
    assert [(entry["marker"], entry["path"]) for entry in body["markers"]] == [
        (marker("a"), "AGENTS.md"),
        (marker("b"), "sub/AGENTS.md"),
    ]
    assert body["repo_name"] == "acme/app"
    assert "synced 2 markers" in run.output
