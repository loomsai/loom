"""The repository-job sandbox on macOS: the Seatbelt profile a job gets, the launcher
that applies it with the job's rlimits, and real jobs under it (macOS only). The
hostile suite (test_repo_job_sandbox_hostile.py) runs on macOS too."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from server.code.app.index import bootstrap, gitrepo, sandbox, seatbelt_exec
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git

darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS's")
ENV = {"PATH": "/usr/bin:/bin"}


def _rules(profile: str) -> list[str]:
    return [line for line in profile.splitlines() if line.startswith("(")]


def test_the_profile_shows_loom_data_only_where_the_jobs_own_paths_lie_inside_it(
    tmp_path: Path, monkeypatch
) -> None:
    """Parents before children, a read-only path last at equal depth: the checkout under
    the repos root is the job's, the repos root around it stays hidden, and a read-only
    .git inside the writable checkout stays read-only."""
    from server.settings import settings

    root = tmp_path / "repos"
    checkout = root / "checkout-x"
    monkeypatch.setattr(settings, "code_repos_root", str(root))
    rules = _rules(sandbox._seatbelt_profile([checkout], [checkout / ".git"], None))
    q = sandbox._quoted

    def at(rule: str, path: Path) -> int:
        return rules.index(f"{rule} (subpath {q(str(path))}))")

    reads = "file-read-data file-read-xattr process-exec"
    hidden = at(f"(deny {reads} file-write*", root)
    mine = at(f"(allow {reads} file-write*", checkout)
    no_write = at("(deny file-write*", checkout / ".git")
    assert hidden < mine < no_write
    assert f"(allow {reads} (subpath {q(str(checkout / '.git'))}))" in rules


def test_the_profile_refuses_the_network_unless_the_job_has_it(tmp_path: Path) -> None:
    plain = sandbox._seatbelt_profile([tmp_path], [], None)
    assert "(deny network*)" in plain and "network-outbound" not in plain
    sock = tmp_path / "egress" / "proxy.sock"
    networked = sandbox._seatbelt_profile([tmp_path], [], (40123, str(sock)))
    assert '(remote ip "localhost:40123")' in networked
    assert f"(path-literal {sandbox._quoted(str(sock.resolve()))})" in networked


def test_the_profile_denies_by_default_and_names_each_refusal(tmp_path: Path) -> None:
    """`(deny default)` leaves process information, System V shared memory and I/O
    Registry properties allowed on macOS 26, so the profile names every refusal; a job
    reaches signals, information and task ports of its own processes alone."""
    rules = sandbox._seatbelt_profile([tmp_path], [], (40123, str(tmp_path / "s")))
    assert rules.startswith("(version 1)\n(deny default)\n") and "(allow default)" not in rules
    ops = "signal process-info* mach-priv-task-port mach-task-read mach-task-inspect\n  mach-task-name"
    for refused in (
        "(deny network*)",
        "(deny mach-lookup)",
        "(deny ipc-posix-shm* ipc-sysv*)",
        "(deny iokit-open iokit-get-properties)",
        f"(deny {ops})",
        f"(allow {ops} (target same-sandbox))",
        '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
    ):
        assert refused in rules
    assert rules.index(f"(deny {ops})") < rules.index(f"(allow {ops} (target same-sandbox))")


def test_a_path_is_quoted_for_the_profile() -> None:
    assert sandbox._quoted('/a "b"\\c') == '"/a \\"b\\"\\\\c"'


def test_the_launcher_carries_the_jobs_rlimits(monkeypatch) -> None:
    """No prlimit on macOS: the launcher sets CPU, file size and the process budget, and
    no Python of the server's runs between fork and exec."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_sandbox_cpu_seconds", 60)
    monkeypatch.setattr(settings, "code_sandbox_max_file_mb", 2)
    monkeypatch.setattr(settings, "code_sandbox_max_pids", 99)
    argv = sandbox._seatbelt_argv(["git", "fetch"], "(version 1)")
    assert argv[:3] == [sys.executable, "-I", str(sandbox._SEATBELT_EXEC)]
    assert json.loads(argv[3]) == {"cpu": 60, "fsize": 2 * 1024 * 1024, "nproc": 99}
    assert argv[4:] == ["(version 1)", "--", "git", "fetch"]
    probe = sandbox._seatbelt_argv(["true"], "(version 1)", budget=False)
    assert json.loads(probe[3])["nproc"] is None


@pytest.mark.parametrize(
    "limits",
    [
        {"cpu": 60, "fsize": 1 << 20},
        [],
        {"cpu": "60", "fsize": 1 << 20, "nproc": 99},
        {"cpu": None, "fsize": 1 << 20, "nproc": 99},
    ],
)
def test_the_launcher_refuses_malformed_limits_or_ones_with_no_process_budget(
    limits: object,
) -> None:
    """Only the probe goes without a budget, and says so (`"nproc": null`): limits that
    leave the key out, or that are malformed, run nothing, exit 126. The profile allows
    everything, so a launcher that went on would print RAN."""
    profile = "(version 1) (allow default)"
    launcher = [
        sys.executable,
        "-I",
        str(sandbox._SEATBELT_EXEC),
        json.dumps(limits),
        profile,
        "--",
    ]
    done = subprocess.run(
        [*launcher, "/bin/echo", "RAN"],
        capture_output=True,
        timeout=20,
        start_new_session=True,  # a launcher that runs the job ends its process group
    )
    assert done.returncode == 126, done
    assert b"RAN" not in done.stdout


@pytest.mark.parametrize(
    ("chosen", "readable"),
    [("Xcode.app/Contents/Developer", "Xcode.app"), ("CommandLineTools", "CommandLineTools")],
)
def test_the_chosen_xcode_is_readable_as_its_bundle(
    tmp_path: Path, monkeypatch, chosen: str, readable: str
) -> None:
    """The link `xcode-select` keeps, and the Xcode bundle it points into, named as the
    bundle itself; a target outside a bundle (the command line tools) as it is."""
    (tmp_path / chosen).mkdir(parents=True)
    link = tmp_path / "xcode_select_link"
    link.symlink_to(tmp_path / chosen)
    monkeypatch.setattr(sandbox, "_XCODE_SELECT_LINK", str(link))
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    expected = (str(link), os.path.realpath(tmp_path / readable))
    assert sandbox._developer_dirs() == expected


@pytest.fixture
def no_xcode_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """No `xcode-select -s` ran: no link, and `xcode-select -p` is a script in
    `tmp_path` (which a test writes) whose answer is cached afresh."""
    monkeypatch.setattr(sandbox, "_XCODE_SELECT_LINK", str(tmp_path / "missing-link"))
    monkeypatch.setattr(sandbox, "_XCODE_SELECT", str(tmp_path / "xcode-select"))
    monkeypatch.setattr(sandbox, "_XCODE_DEFAULT", str(tmp_path / "missing-xcode"))
    monkeypatch.delenv("DEVELOPER_DIR", raising=False)
    sandbox._xcode_select_default.cache_clear()
    yield tmp_path
    sandbox._xcode_select_default.cache_clear()


def _xcode_select(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def _system_rule(tmp_path: Path) -> str:
    rules = _rules(sandbox._seatbelt_profile([tmp_path / "job"], [], None))
    return next(rule for rule in rules if rule.startswith("(allow file-read* process-exec"))


def test_without_the_link_the_profile_names_the_xcode_xcrun_falls_back_to(
    no_xcode_link: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no link xcrun searches for an Xcode (Xcode.app before the command line
    tools), and /usr/bin/git runs the git inside it: the profile names the directory
    `xcode-select -p` prints, run without the server's DEVELOPER_DIR, which a job does
    not carry and which would replace the answer. A DEVELOPER_DIR a tier may forward is
    named too, each as its bundle."""
    tmp_path = no_xcode_link
    xcode = tmp_path / "Xcode.app" / "Contents" / "Developer"
    forwarded = tmp_path / "Other.app" / "Contents" / "Developer"
    xcode.mkdir(parents=True)
    forwarded.mkdir(parents=True)
    _xcode_select(
        tmp_path / "xcode-select", f'[ -z "$DEVELOPER_DIR" ] && [ "$1" = -p ] && echo {xcode}'
    )
    monkeypatch.setenv("DEVELOPER_DIR", str(forwarded))
    system = _system_rule(tmp_path)
    for bundle in ("Xcode.app", "Other.app"):
        assert f"(subpath {sandbox._quoted(os.path.realpath(tmp_path / bundle))})" in system


@pytest.mark.parametrize("answer", ["exit 1", "echo relative/Developer", "echo /no/such/dir"])
def test_an_unusable_xcode_select_answer_falls_back_to_xcode_or_nothing(
    no_xcode_link: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """`xcode-select -p` failing or printing no directory: the default Xcode if it is
    there, else no developer directory (a git job then fails; none runs unconfined)."""
    tmp_path = no_xcode_link
    _xcode_select(tmp_path / "xcode-select", answer)
    assert sandbox._developer_dirs() == ()
    xcode = tmp_path / "Xcode.app" / "Contents" / "Developer"
    xcode.mkdir(parents=True)
    monkeypatch.setattr(sandbox, "_XCODE_DEFAULT", str(xcode))
    sandbox._xcode_select_default.cache_clear()
    assert sandbox._developer_dirs() == (os.path.realpath(tmp_path / "Xcode.app"),)


@pytest.mark.parametrize(
    ("remote", "refused"),
    [
        ("git@github.com:acme/widgets.git", True),
        ("ssh://git@git.example.com/acme/widgets.git", True),
        ("https://github.com/acme/widgets.git", False),
        ("/srv/mirrors/widgets.git", False),
    ],
)
@pytest.mark.parametrize("seatbelt", [True, False], ids=["macos", "linux"])
def test_only_the_macos_sandbox_refuses_an_ssh_remote(
    monkeypatch, remote: str, refused: bool, seatbelt: bool
) -> None:
    monkeypatch.setattr(sandbox, "_SEATBELT", seatbelt)
    monkeypatch.setattr(sandbox, "_available", True)
    expected = sandbox.SEATBELT_SSH_REFUSAL if refused and seatbelt else ""
    assert sandbox.remote_refusal(remote) == expected
    monkeypatch.setattr(sandbox, "_available", False)  # plain processes: ssh runs
    assert sandbox.remote_refusal(remote) == ""


@pytest.mark.parametrize(
    ("soft", "hard", "per_uid"),
    [
        (6000, 9000, 6000),  # a server launchd starts (`launchctl limit maxproc`)
        (6000, 6000, 6000),  # one started from a shell
        (2666, 4000, 2666),  # a smaller Mac
        (9000, 9000, 6000),  # a soft limit above kern.maxprocperuid
    ],
)
def test_jobs_at_the_default_budget_never_run_the_uid_out_of_processes(
    monkeypatch, soft: int, hard: int, per_uid: int
) -> None:
    """macOS's fork checks the uid's process count against the soft RLIMIT_NPROC, which
    a user may set no higher than kern.maxprocperuid, not against the hard limit: each
    job forking to its limit takes at most half of what the uid has left under that
    ceiling, so jobs started on top of each other's processes leave the server room to
    fork, and the job that would get too little is refused."""
    from server.settings import Settings

    budget = Settings.model_fields["code_sandbox_max_pids"].default
    limits = {"cpu": 60, "fsize": 1 << 20, "nproc": budget}
    running = 600
    ceiling = min(soft, per_uid)
    set_to: list[tuple[int, int]] = []
    monkeypatch.setattr(seatbelt_exec, "_pids", lambda kind, which: list(range(running)))
    monkeypatch.setattr(seatbelt_exec, "_maxprocperuid", lambda: per_uid)
    monkeypatch.setattr(seatbelt_exec.resource, "getrlimit", lambda which: (soft, hard))
    monkeypatch.setattr(
        seatbelt_exec.resource,
        "setrlimit",
        lambda which, pair: (
            set_to.append(pair) if which == seatbelt_exec.resource.RLIMIT_NPROC else None
        ),
    )
    assert seatbelt_exec.limit(limits) == ""
    assert set_to[-1][0] - running == min(budget, (ceiling - running) // 2)
    while seatbelt_exec.limit(limits) == "":
        nproc, nproc_hard = set_to[-1]
        assert nproc == nproc_hard
        assert ceiling - nproc >= nproc - running  # the uid keeps as much as the job got
        running = nproc  # the job fork-bombed to its limit and is still running
    assert ceiling - running >= seatbelt_exec._MIN_PIDS


def test_a_budget_below_the_floor_is_the_setting_itself() -> None:
    assert seatbelt_exec.nproc_limit(100, 6000, 16) == 116
    assert seatbelt_exec.nproc_limit(5990, 6000, 16) is None


@darwin_only
def test_the_launcher_refuses_a_job_the_uid_has_no_processes_left_for() -> None:
    """A process limit below what the uid already runs: the launcher runs nothing, exit 126."""
    limits = json.dumps({"cpu": 60, "fsize": 1 << 20, "nproc": 2048})
    launcher = f"{sys.executable} -I {sandbox._SEATBELT_EXEC} '{limits}' '(version 1)' --"
    done = subprocess.run(
        ["/bin/sh", "-c", f"ulimit -u 10 && exec {launcher} /bin/echo RAN"],
        capture_output=True,
        timeout=20,
    )
    assert done.returncode == 126, done
    assert b"RAN" not in done.stdout
    assert b"too few left for the job" in done.stderr, done.stderr


@darwin_only
def test_the_probe_finds_the_sandbox_while_the_uid_has_few_processes_left() -> None:
    """The probe checks that the profile applies, not the uid's process budget: a busy
    uid at start must not leave every later job unconfined. 60 free processes leave room
    for the uid's other processes, yet a budgeted job would get under 30 of them, short of
    the 64 `nproc_limit` asks."""
    running = len(seatbelt_exec._pids(seatbelt_exec._PROC_UID_ONLY, os.getuid()))
    assert seatbelt_exec.nproc_limit(running + 5, running + 60, 2048) is None
    probe = "from server.code.app.index import sandbox; print(sandbox._probe_seatbelt())"
    done = subprocess.run(
        ["/bin/sh", "-c", f'ulimit -S -u {running + 60} && exec {sys.executable} -c "{probe}"'],
        capture_output=True,
        timeout=60,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert done.stdout.strip().splitlines()[-1:] == [b"True"], done


@darwin_only
def test_the_launcher_budgets_from_the_soft_process_limit() -> None:
    """A soft RLIMIT_NPROC below the hard one (as launchd gives a server): the job gets
    half of what is left under the soft limit, never a limit above it."""
    running = len(seatbelt_exec._pids(seatbelt_exec._PROC_UID_ONLY, os.getuid()))
    soft = running + 400
    limits = json.dumps({"cpu": 60, "fsize": 1 << 20, "nproc": 2048})
    launcher = (
        f"{sys.executable} -I {sandbox._SEATBELT_EXEC} '{limits}' '(version 1) (allow default)' --"
    )
    show = "import resource; print(*resource.getrlimit(resource.RLIMIT_NPROC))"
    done = subprocess.run(
        [
            "/bin/sh",
            "-c",
            f'ulimit -S -u {soft} && exec {launcher} {sys.executable} -I -c "{show}"',
        ],
        capture_output=True,
        timeout=20,
        start_new_session=True,  # the launcher ends its process group when the job exits
    )
    assert done.returncode == 0, done
    job_soft, job_hard = map(int, done.stdout.split())
    assert job_soft == job_hard and job_soft <= running + 200 + 32, done.stdout


def test_the_launcher_looks_a_program_up_before_it_confines(monkeypatch) -> None:
    monkeypatch.setenv("PATH", "/bin")
    assert seatbelt_exec.program("/bin/sh") == "/bin/sh"
    assert seatbelt_exec.program("sh") == "/bin/sh"
    assert seatbelt_exec.program("no-such-program-loom") == "no-such-program-loom"


@darwin_only
def test_macos_runs_repository_jobs_in_the_sandbox() -> None:
    assert sandbox._probe() is True


@darwin_only
async def test_a_job_writes_only_its_own_paths_and_reports_its_status(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sandbox, "_available", True)
    mine, other = tmp_path / "mine", tmp_path / "other"
    mine.mkdir()
    other.mkdir()
    done = await sandbox.run_sandboxed(
        ["sh", "-c", f"echo a > {mine}/f; echo b > {other}/f; echo c > ~/f; exit 3"],
        env=ENV,
        timeout_s=20,
        writable=[mine],
        merge_stderr=True,
    )
    assert done.returncode == 3, done.stdout
    assert (mine / "f").read_text() == "a\n"
    assert not (other / "f").exists()
    killed = await sandbox.run_sandboxed(["sh", "-c", "kill -9 $$"], env=ENV, timeout_s=20)
    assert killed.returncode == 128 + 9


@darwin_only
async def test_a_network_job_gets_the_relay_on_its_own_port(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(sandbox, "_available", True)
    monkeypatch.setattr(settings, "code_egress_idle_timeout_s", 42.0)
    seen: list[str] = []
    real_exec = sandbox.asyncio.create_subprocess_exec

    async def capture(*argv, **kw):
        seen.extend(argv)
        return await real_exec(*argv, **kw)

    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", capture)
    done = await sandbox.run_sandboxed(
        ["sh", "-c", "echo $HTTPS_PROXY"], env=ENV, timeout_s=20, network=True
    )
    port = int(done.stdout.decode().strip().rsplit(":", 1)[1])
    assert port > 0
    serve = seen.index("serve-fd")
    assert seen[serve + 3 : serve + 5] == ["42.0", "--"]
    assert f'(remote ip "localhost:{port}")' in seen[seen.index("--") - 1]


def _source(path: Path) -> str:
    """A one-commit repository on this disk; its head."""
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "main.py").write_text("print('ok')\n")
    git(path, "add", "main.py")
    git(path, "commit", "-qm", "initial")
    return git(path, "rev-parse", "HEAD").strip()


@darwin_only
async def test_a_fetch_from_a_local_mirror_runs_in_the_sandbox(tmp_path: Path, monkeypatch) -> None:
    """The ingest pass's git job for a repository on this disk: the source mounted
    read-only, the mirror the one writable path."""
    monkeypatch.setattr(sandbox, "_available", True)
    head = _source(tmp_path / "source")
    mirror = tmp_path / "mirror.git"
    git(tmp_path, "init", "-q", "--bare", str(mirror))
    await gitrepo.fetch(str(mirror), str(tmp_path / "source"), "main")
    assert git(mirror, "rev-parse", "refs/heads/main").strip() == head


@darwin_only
async def test_relative_paths_mean_the_same_inside_the_job(tmp_path: Path, monkeypatch) -> None:
    """Mirrors are named relative to the server's directory (`var/code_repos/...`), and a
    local remote may be too: the job resolves both there, as the profile does, not in
    its scratch directory."""
    monkeypatch.setattr(sandbox, "_available", True)
    head = _source(tmp_path / "source")
    git(tmp_path, "init", "-q", "--bare", "mirror.git")
    monkeypatch.chdir(tmp_path)
    await gitrepo.fetch("mirror.git", "source", "main")
    assert git(tmp_path / "mirror.git", "rev-parse", "refs/heads/main").strip() == head
    # The first clone too: a relative target would be cloned into the job's scratch.
    cfg = repo_config(git_dir="clone.git", git_remote="source")
    assert await bootstrap.clone_mirror(cfg) == ""
    assert git(tmp_path / "clone.git", "rev-parse", "refs/heads/main").strip() == head


@darwin_only
async def test_adding_a_repository_from_the_page_passes_the_sandbox_check(monkeypatch) -> None:
    """code.repo.add and add_branch need the repository-job sandbox; macOS has one, so
    neither needs LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED."""
    from server.code.app import repo_admin
    from server.settings import settings

    monkeypatch.setattr(sandbox, "_available", None)
    monkeypatch.setattr(settings, "code_self_service_git_unsandboxed", False)
    await repo_admin._require_sandbox()
    assert sandbox.sandbox_state() is True
