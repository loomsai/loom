"""Runs one session of a long task in a container and adds its row to a sessions file.

    python3 bench/issue_fix_long/run.py image
    python3 bench/issue_fix_long/run.py session --task python__mypy-21528 --arm none --out var/runs
    python3 bench/issue_fix_long/run.py settings >> .env      # then start the Loom stack
    python3 bench/issue_fix_long/run.py index --task python__mypy-21528
    python3 bench/issue_fix_long/run.py session --task python__mypy-21528 --arm loom --out var/runs
    python3 bench/issue_fix_long/by_task.py var/runs/sessions.tsv

`image` builds the sandbox (the Dockerfile beside this file). `session` makes a container from it,
checks the task's repository out at its base commit as one commit, installs it, closes the code
hosts to the container, gives the agent the bug report and one hour, and keeps the agent's stream,
its patch and one row of sessions.tsv under --out. `--dry-run` stops before the agent: it spends
nothing and proves the checkout and the install. A session spends model money.

Arm `loom` is the same session with this repository's plugin loaded and two of its switches off
(conversation capture and the working-memory note), on the Docker network of the server container
--server names, against --loom-url as the container reaches it. The server holds the task's
repository indexed at its base commit, and the token `index` wrote under --tokens reads that code
namespace and no other task's. A session whose stream does not show the plugin and its tools gets
no row, and neither does one whose stream does not end in the agent's successful result with its
bill (the hour ran out, the key was refused, a provider failed).

The model key is read from the file --api-key-file names (default: the ANTHROPIC_API_KEY of this
process). The runner hands it and the Loom token to the agent's process only and writes them to
no command line and, the token file of `index` apart, to no file. They are in the agent's
environment, so a command of the agent that prints its environment puts them into the kept stream.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
IMAGE = "loom-issue-fix-long"
MODEL = "claude-sonnet-5-5"
WALL_CAP_S = 60 * 60
COLUMNS = (
    "task repository arm repetition dollars wall_seconds answered_requests graded resolved".split()
)
CODE_HOSTS = (
    "github.com api.github.com raw.githubusercontent.com codeload.github.com gist.github.com "
    "objects.githubusercontent.com patch-diff.githubusercontent.com gitlab.com bitbucket.org"
)
MASTER = ("python/mypy", "sympy/sympy")  # the repositories whose main branch has that name
# pip's arguments in the checkout, by repository: the package and what its own tests import.
INSTALL = {
    "astropy/astropy": "-e .[test]",
    # black's test plugin reads a setting pytest 9.2 warns about, and black fails on a warning
    "psf/black": "-e .[d,jupyter] --group tests 'pytest<9.2'",
    "pydata/xarray": "-e . pytest-mypy-plugins pytest-asyncio pytest-timeout pytest-env "
    "pytest-xdist hypothesis dask[array,dataframe,distributed] netCDF4 h5netcdf[h5py] zarr cftime "
    "scipy bottleneck flox",
    # pylint's test requirements install it as a copy; the second command makes it editable
    "pylint-dev/pylint": "-r requirements_test_min.txt && pip install --no-deps -e .",
    "python/mypy": "-e . -r test-requirements.txt",
    "sympy/sympy": "-e .[dev]",
}


# The server's settings, after preregistration.txt beside this file. Auth on, so the server holds
# a session to its token's namespaces. The embedder the image carries: an index needs a real one,
# and this one costs nothing. Then what the published server switched on, the caches and the trace
# log it switched off so no session is served what an earlier one left, and the background work it
# switched off so an index stays at its commit.
SERVER = """
AUTH_REQUIRED=true EMBEDDING_MODEL=local EMBEDDING_DIM=384
CODE_GRAPH_STATS_ENABLED=true CODE_SEARCH_REPORT_PROSE=true
MEMORY_SEARCH_DEFAULT_NAMESPACE_SCOPE=all_mine
CODE_SEARCH_MEMO_ENABLED=false EMBEDDING_CACHE_SIZE=0 EMBEDDING_CACHE_SHARED=false
CODE_ASK_LLM_CACHE=false CODE_ASK_NEGATIVE_CACHE_TTL_S=0 CODE_ASK_CACHE_THRESHOLD=1.0
MEMORY_ASK_LLM_CACHE_DEFAULT=false MEMORY_SEARCH_REINFORCEMENT_WEIGHT=0
CODE_TRACE_LOG_ENABLED=false MEMORY_EXTRACT_SESSION_CAPTURES=false
CODE_INGEST_ENABLED=false CODE_FETCH_STALE_AFTER_SECONDS=0 CODE_SCIP_FULL_ENABLED=false
CODE_SCIP_DELTA_ENABLED=false CODE_SCIP_TS_DELTA_ENABLED=false CODE_SCIP_PY_DELTA_ENABLED=false
CODE_SCIP_GO_DELTA_ENABLED=false CODE_SCIP_JVM_DELTA_ENABLED=false
CODE_CROSSREF_ENABLED=false CODE_BACKPORT_GAPS_ENABLED=false CODE_COVERAGE_NOTIFY_ENABLED=false
CODE_MIRROR_WARMUP=false CODE_MIRROR_FETCH_INTERVAL_S=0 CODE_MIRROR_GC_INTERVAL_H=0
"""


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], text=True, capture_output=True, check=False)


def sh(name: str, script: str, user: str = "agent", cwd: str = "/work") -> str:
    done = docker("exec", "--user", user, "--workdir", cwd, name, "sh", "-ec", script)
    if done.returncode:
        sys.exit(f"{name}: `{script[:80]}` failed\n{done.stdout[-2000:]}{done.stderr[-2000:]}")
    return done.stdout


def tasks() -> list[dict[str, Any]]:
    """The 23 long tasks with their base commits: the timeline's list marks them."""
    listed = json.loads((HERE.parent / "issue_fix_timeline/tasks.json").read_text(encoding="utf-8"))
    return [t for t in listed if t.get("long")]


def task_of(task_id: str) -> dict[str, Any]:
    found = [t for t in tasks() if t["id"] == task_id]
    if not found:
        sys.exit(f"{task_id} is not one of the 23 long tasks ({HERE / 'tasks.json'} lists them)")
    return found[0]


def org(task: dict[str, Any]) -> str:
    """An org a task: the server takes the first index of a repository in an org as the
    repository's trunk and the others as its branches, and every task's index is to be a trunk."""
    return task["id"].lower().replace("__", "-")


def code_namespace(task: dict[str, Any]) -> str:
    return "code-" + org(task)


def branch(task: dict[str, Any]) -> str:
    return "master" if task["repository"] in MASTER else "main"


def settings() -> str:
    """The lines a Loom stack's .env needs for the 23 tasks: one org, one code namespace and one
    clone a task, then SERVER."""
    entries = [
        {
            "org": org(t),
            "namespace": code_namespace(t),
            "repo": t["repository"],
            "git_branch": branch(t),
            "git_dir": f"var/code_repos/{code_namespace(t)}.git",
        }
        for t in tasks()
    ]
    repos = f"CODE_REPOS_JSON={json.dumps(entries, separators=(',', ':'))}"
    return "\n".join(f"LOOM_{line}" for line in (repos, *SERVER.split()))


def index(args: argparse.Namespace) -> None:
    """One task's repository indexed at its base commit in the server container --server names,
    from a clone that ends at that commit, with its graph statistics, and a token that reads it.
    It restarts that container, so one `index` runs at a time and no session runs beside it."""
    task = task_of(args.task)
    name, base = code_namespace(task), task["base_commit"]
    git = f"git -C /app/var/code_repos/{name}.git"
    cut = (
        f"{git} for-each-ref --format='delete %(refname)' | {git} update-ref --stdin"
        f" && {git} update-ref refs/heads/{branch(task)} {base}"
        f" && {git} reflog expire --expire=now --all && {git} gc --prune=now -q"
    )
    scope = ["--org", org(task), "--namespace", name]
    for command in (
        ["loom", "code", "init", *scope],
        ["sh", "-ec", cut],
        ["loom", "code", "backfill", *scope, "--commit", base, "--embed"],
    ):
        if subprocess.run(["docker", "exec", args.server, *command], check=False).returncode:
            sys.exit(f"{args.task}: `{' '.join(command)[:60]}` failed in {args.server}")
    # The index's graph statistics (file ranks, the map between tests and sources) are computed
    # when the server's workers start and find an index without them: restart it and wait.
    docker("restart", args.server)
    for _ in range(120):
        time.sleep(10)
        stats = docker("exec", args.server, "loom", "code", "stats", *scope).stdout
        if re.search(r'symbol_stats_summary\s+\{"n": [1-9]', stats):
            break
    else:
        sys.exit(f"{args.task}: no graph statistics 20 minutes after {args.server} restarted")
    memory = name.replace("code-", "fix-", 1)
    mint = ["loom", "mint-token", "--subject", "issue-fix-long", "--org", org(task)]
    minted = docker("exec", args.server, *mint, "--namespaces", memory, name, "--saves-to", memory)
    if minted.returncode:
        sys.exit(f"{args.task}: no token\n{minted.stderr[-1000:]}")
    file = Path(args.tokens) / f"{args.task}.txt"
    file.parent.mkdir(parents=True, exist_ok=True)
    file.touch(mode=0o600)
    file.write_text(minted.stdout.strip().splitlines()[-1], encoding="utf-8")
    print(f"{args.task}: indexed at {base[:10]} in {name}; token in {file}")


def bug_report(task: dict[str, Any]) -> str:
    """The report's title, an empty line and its body, as the code host gives them now."""
    number = task["id"].rsplit("-", 1)[1]
    kind = f"pulls/{number[2:]}" if number.startswith("pr") else f"issues/{number}"
    url = f"https://api.github.com/repos/{task['repository']}/{kind}"
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=60) as answer:
        report = json.load(answer)
    return f"{report['title']}\n\n{report['body'] or ''}"


def prompt(task: dict[str, Any], report: str) -> str:
    return (
        "Fix this bug to solve the issue based on ../manual.yaml:\n"
        f"  instance_id: {task['id']}\n  repo: {task['repository']}\n"
        f"  base_commit: {task['base_commit']}\n  problem_statement: {report}"
    )


def prepare(name: str, task: dict[str, Any], network: str) -> None:
    """The container, the checkout at the base commit, the install, and the code hosts closed."""
    made = docker(
        *("create", "--name", name, "--cpus", "3", "--memory", "4g", "--pids-limit", "4096"),
        *("--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
        *(("--network", network) if network else ()),
        *(IMAGE, "sleep", "infinity"),
    )
    if made.returncode:
        sys.exit(f"{name}: no container (is the image built?)\n{made.stderr}")
    for step in (("start", name), ("cp", str(HERE / "manual.yaml"), f"{name}:/work/manual.yaml")):
        done = docker(*step)
        if done.returncode:
            sys.exit(f"{name}: docker {step[0]} failed\n{done.stderr}")
    sh(
        name,
        f"git init -q testbed && cd testbed "
        f"&& git remote add origin https://github.com/{task['repository']}.git "
        f"&& git fetch -q --depth 1 origin {task['base_commit']} "
        f"&& git checkout -q --detach FETCH_HEAD && rm -f .git/FETCH_HEAD "
        f"&& (pip install {INSTALL[task['repository']]}) > ../setup.log 2>&1",
    )
    hosts = "".join(f"0.0.0.0 {host}\\n" for host in CODE_HOSTS.split())
    sh(name, f"printf '{hosts}' >> /etc/hosts", user="root")


def measures(stream: Path) -> tuple[float, int, bool]:
    """A session's dollars (0 unless it ended in a successful result) and model requests, and
    whether Loom's plugin and tools were loaded, from the agent's own stream."""
    dollars, requests, loom = 0.0, set(), False
    for line in stream.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a line the kill cut
        if row.get("type") == "assistant":
            requests.add(row.get("message", {}).get("id"))
        if row.get("type") == "result" and row.get("subtype") == "success":
            dollars = 0.0 if row.get("is_error") else float(row.get("total_cost_usd") or 0)
        if row.get("type") == "system" and row.get("subtype") == "init":
            served = [m for m in row.get("mcp_servers", []) if "loom" in str(m.get("name"))]
            loom = any(m.get("status") == "connected" for m in served) and any(
                "loom" in str(plugin.get("name")) for plugin in row.get("plugins", [])
            )
    return dollars, len(requests), loom


def session(args: argparse.Namespace) -> None:
    task, out = task_of(args.task), Path(args.out)
    arm = {"none": "N", "loom": "L"}[args.arm]
    name = f"issue-fix-long-{args.task}-{arm}-{args.repetition}".lower()
    cell = out / args.task / f"{arm}-{args.repetition}"
    if cell.exists():
        sys.exit(f"{cell} exists: a session is never run over")
    if not docker("inspect", name).returncode:
        sys.exit(f"a container named {name} exists: that session is running")
    # What the agent's process is handed, and nothing else of this shell's environment.
    env, network = {}, ""
    if not args.dry_run:
        key = Path(args.api_key_file).read_text().strip() if args.api_key_file else ""
        env["ANTHROPIC_API_KEY"] = key or os.environ.get("ANTHROPIC_API_KEY", "")
        if not env["ANTHROPIC_API_KEY"]:
            sys.exit("no model key: name its file with --api-key-file or set ANTHROPIC_API_KEY")
    if arm == "L" and not args.dry_run:
        mode = docker("inspect", "--format", "{{.HostConfig.NetworkMode}}", args.server)
        network = mode.stdout.strip()
        if not network:
            sys.exit(f"no container named {args.server}: start the Loom stack, or name --server")
        env |= {
            "LOOM_BASE_URL": args.loom_url,
            "LOOM_API_KEY": (Path(args.tokens) / f"{args.task}.txt").read_text().strip(),
            "LOOM_CAPTURE_CONVERSATIONS": "false",
            "LOOM_WORKING_MEMORY": "off",
        }
    said = "" if args.dry_run else prompt(task, bug_report(task))
    command = [
        # the hour's kill is inside the container, so no agent edits on while the patch is read
        *("timeout", "--signal", "KILL", str(WALL_CAP_S)),
        *("claude", "--print", "--output-format", "stream-json", "--verbose", "--model", MODEL),
        *("--include-hook-events", "--dangerously-skip-permissions"),
        *("--disallowedTools", "WebSearch,WebFetch"),
        *(("--plugin-dir", "/work/plugin") if arm == "L" else ()),
    ]
    try:
        prepare(name, task, network)
        if args.dry_run:
            print(f"{args.task}: checked out and installed; no agent ran")
            return
        if arm == "L":
            copied = docker("cp", str(args.plugin_dir), f"{name}:/work/plugin")
            if copied.returncode:
                sys.exit(f"{name}: the plugin was not copied\n{copied.stderr}")
        cell.mkdir(parents=True)  # nothing before this leaves a cell, so a failed start reruns
        (cell / "prompt.txt").write_text(said, encoding="utf-8")
        (cell / "setup.log").write_text(sh(name, "cat setup.log"), encoding="utf-8")
        started = time.monotonic()
        with (
            open(cell / "prompt.txt", "rb") as stdin,
            open(cell / "stream.jsonl", "wb") as stream,
        ):
            # `--env NAME` takes the value from this call's environment: none is an argument.
            subprocess.run(
                ["docker", "exec", "--interactive", *(x for k in env for x in ("--env", k))]
                + ["--workdir", "/work/testbed", name, *command],
                stdin=stdin,
                stdout=stream,
                env=os.environ | env,
                check=False,
            )
        seconds = time.monotonic() - started
        # Against the base commit, so a fix the agent committed is in the patch too.
        staged = f"git add -A && git diff --cached {task['base_commit']}"
        (cell / "patch.diff").write_text(sh(name, staged, cwd="/work/testbed"), encoding="utf-8")
    finally:
        docker("rm", "--force", "--volumes", name)
    dollars, requests, loom = measures(cell / "stream.jsonl")
    if not dollars:
        sys.exit(f"{args.task} {arm}: the stream does not end in a successful result; no row")
    if loom != (arm == "L"):
        sys.exit(
            f"{args.task} {arm}: the stream shows Loom {'loaded' if loom else 'not loaded'}; no row"
        )
    rows = out / "sessions.tsv"
    new = not rows.exists()
    with open(rows, "a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        if new:
            writer.writerow(COLUMNS)
        row = (args.task, task["repository"], arm, args.repetition, f"{dollars:.6f}")
        writer.writerow((*row, f"{seconds:.1f}", requests, "no", ""))
    print(
        f"{args.task} {arm} {args.repetition}: ${dollars:.3f}, {seconds:.0f} s, {requests} requests"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("image", help="build the sandbox image")
    run = sub.add_parser("session", help="run one session and add its row")
    run.add_argument("--task", required=True)
    run.add_argument("--arm", choices=("none", "loom"), required=True)
    run.add_argument("--repetition", type=int, default=1)
    run.add_argument("--out", required=True)
    run.add_argument("--api-key-file", default="")
    run.add_argument("--loom-url", default="http://loom:7777", help="as the container reaches it")
    run.add_argument("--plugin-dir", default=HERE.parents[1] / "integrations/claude-code-plugin")
    run.add_argument("--dry-run", action="store_true")
    sub.add_parser("settings", help="print the lines a Loom stack's .env needs for the 23 tasks")
    ix = sub.add_parser("index", help="index one task's repository at its base commit")
    ix.add_argument("--task", required=True)
    for both in (run, ix):
        both.add_argument("--server", default="loom-server", help="the Loom server's container")
        both.add_argument(
            "--tokens", default="var/issue-fix-long/tokens", help="the tokens' folder"
        )
    args = ap.parse_args()
    if args.action == "image":
        sys.exit(
            subprocess.run(["docker", "build", "-t", IMAGE, str(HERE)], check=False).returncode
        )
    if args.action == "settings":
        print(settings())
    elif args.action == "index":
        index(args)
    else:
        session(args)


if __name__ == "__main__":
    main()
