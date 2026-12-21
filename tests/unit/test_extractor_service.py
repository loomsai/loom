"""The reference extractor's HTTP service: the token on every `/v1` call, what
it declares, an extraction run in a child process, typed refusals, and the
limits on one extraction (time, memory, output size) with the child's empty
environment, and each system's confinement (Linux: prctl and seccomp; macOS:
Seatbelt). The misbehaving children are small modules that replace the
child's `extract`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import sys
import tempfile
import textwrap
from pathlib import Path

import httpx
import pytest

from loom_extractor import service

TOKEN = "t" * 24
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _client(**config: object) -> httpx.AsyncClient:
    app = service.create_app(service.Config(token=TOKEN, **config))  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x")


async def test_every_v1_call_needs_the_token_and_health_does_not() -> None:
    async with _client() as c:
        assert (await c.get("/healthz")).status_code == 200
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
            r = await c.get("/v1/capabilities", headers=headers)
            assert r.status_code == 401 and r.json()["error"]["code"] == "unauthorized"
            r = await c.post("/v1/extract?format=text", content=b"x", headers=headers)
            assert r.status_code == 401


def test_the_service_refuses_to_start_without_a_long_enough_token() -> None:
    for env in ({}, {"LOOM_EXTRACTOR_TOKEN": "short"}):
        with pytest.raises(SystemExit, match="LOOM_EXTRACTOR_TOKEN"):
            service.Config.from_env(env)
    config = service.Config.from_env(
        {"LOOM_EXTRACTOR_TOKEN": TOKEN, "LOOM_EXTRACTOR_MEMORY_MB": "512"}
    )
    assert (config.token, config.memory_mb, config.timeout_s, config.concurrency) == (
        TOKEN,
        512,
        120.0,
        1,
    )
    for name, value in (
        ("CONCURRENCY", "0"),
        ("TIMEOUT_S", "0"),
        ("TIMEOUT_S", "nan"),
        ("TIMEOUT_S", "inf"),
        ("MEMORY_MB", "0"),
        ("MAX_BYTES", "0"),
        ("MAX_ARTIFACT_BYTES", "0"),
    ):
        with pytest.raises(SystemExit, match=f"LOOM_EXTRACTOR_{name} must be a number above 0"):
            service.Config.from_env(
                {"LOOM_EXTRACTOR_TOKEN": TOKEN, f"LOOM_EXTRACTOR_{name}": value}
            )


def test_the_service_refuses_root_and_the_capabilities_that_lift_its_process_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loom_extractor import __main__ as entry

    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(entry.os, "getuid", lambda: 1000)
    monkeypatch.setattr(entry, "permitted_capabilities", lambda: 1 << 10)  # CAP_NET_BIND_SERVICE
    entry.refuse_root()
    for bit in (21, 24):  # CAP_SYS_ADMIN, CAP_SYS_RESOURCE
        monkeypatch.setattr(entry, "permitted_capabilities", lambda bit=bit: 1 << bit)
        with pytest.raises(SystemExit, match="CAP_SYS_ADMIN or CAP_SYS_RESOURCE"):
            entry.refuse_root()
    monkeypatch.setattr(entry.os, "getuid", lambda: 0)
    with pytest.raises(SystemExit, match="root"):
        entry.refuse_root()
    # macOS has no capability sets: root alone is refused there.
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    with pytest.raises(SystemExit, match="root"):
        entry.refuse_root()
    monkeypatch.setattr(entry.os, "getuid", lambda: 501)
    entry.refuse_root()


def test_the_service_refuses_a_machine_its_socket_filter_does_not_cover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loom_extractor import __main__ as entry

    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(entry.platform, "machine", lambda: "riscv64")
    with pytest.raises(SystemExit, match="no socket filter for riscv64"):
        entry.refuse_unfiltered_machine()
    monkeypatch.setattr(entry.platform, "machine", lambda: "aarch64")
    entry.refuse_unfiltered_machine()
    # Seatbelt does not depend on the architecture; another system has no confinement.
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    monkeypatch.setattr(entry.platform, "machine", lambda: "riscv64")
    entry.refuse_unfiltered_machine()
    monkeypatch.setattr(entry.sys, "platform", "win32")
    entry.refuse_unfiltered_machine()
    monkeypatch.setattr(entry.sys, "platform", "unsupported")
    with pytest.raises(SystemExit, match="no confinement for unsupported"):
        entry.refuse_unfiltered_machine()


def test_a_refused_start_exits_with_its_own_status_and_says_why(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A start refused for what a restart would not change (its privileges, the kernel,
    its settings) exits EX_CONFIG, so a supervisor does not restart it."""
    from loom_extractor import __main__ as entry

    def refused() -> None:
        raise SystemExit("LOOM_EXTRACTOR_PRIVATE_DIR needs Landlock")

    def serve(*args: object, **kwargs: object) -> None:
        raise AssertionError("a refused start serves nothing")

    monkeypatch.setattr(entry, "refuse_root", refused)
    monkeypatch.setattr(entry.uvicorn, "run", serve)
    with pytest.raises(SystemExit) as exit_:
        entry.main()
    assert exit_.value.code == entry.EXIT_REFUSED_TO_START == 78
    assert "LOOM_EXTRACTOR_PRIVATE_DIR needs Landlock" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LOOM_EXTRACTOR_MEMORY_MB", "abc"),
        ("LOOM_EXTRACTOR_TIMEOUT_S", "2m"),
        ("LOOM_EXTRACTOR_PORT", "x"),
    ],
)
def test_a_setting_that_is_not_a_number_refuses_the_start_and_is_named(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str, value: str
) -> None:
    from loom_extractor import __main__ as entry

    def serve(*args: object, **kwargs: object) -> None:
        raise AssertionError("a refused start serves nothing")

    for check in ("refuse_root", "refuse_unfiltered_machine", "refuse_unconfinable", "check_ocr"):
        monkeypatch.setattr(entry, check, lambda *args: None)
    monkeypatch.setattr(entry, "no_new_privileges", lambda: None)
    monkeypatch.setattr(entry, "no_dump", lambda: None)
    monkeypatch.setattr(entry.uvicorn, "run", serve)
    monkeypatch.setattr(entry.os, "environ", {"LOOM_EXTRACTOR_TOKEN": TOKEN, name: value})
    with pytest.raises(SystemExit) as exit_:
        entry.main()
    assert exit_.value.code == entry.EXIT_REFUSED_TO_START
    assert f"{name} must be" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "linux", reason="capability sets and /proc are Linux's")
def test_the_permitted_set_is_read_from_the_status_and_its_absence_refused() -> None:
    from loom_extractor import __main__ as entry

    status = "Name:\tpython\nCapInh:\t0000000000000000\nCapPrm:\t0000000001000000\n"
    assert entry.permitted_capabilities(status) == 1 << 24  # permitted, not effective
    with pytest.raises(SystemExit, match="capabilities"):
        entry.permitted_capabilities("Name:\tpython\n")
    own = next(
        int(line.split()[1], 16)
        for line in Path("/proc/self/status").read_text().splitlines()
        if line.startswith("CapPrm:")
    )
    assert entry.permitted_capabilities() == own


@pytest.mark.skipif(
    sys.platform != "linux", reason="no-new-privileges is Linux's; a macOS child can exec nothing"
)
async def test_a_child_cannot_gain_privileges_on_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _child(
        tmp_path,
        monkeypatch,
        """
        import ctypes
        raise ExtractionError("corrupt", str(ctypes.CDLL(None).prctl(39, 0, 0, 0, 0)))
        """,
    )
    r = await _extract()
    assert r.json()["error"]["message"] == "1"  # PR_GET_NO_NEW_PRIVS


async def test_capabilities_declare_each_parsed_format_and_its_options() -> None:
    async with _client(max_bytes=1000) as c:
        d = (await c.get("/v1/capabilities", headers=AUTH)).json()
    assert d["contract_version"] == 1 and d["max_bytes"] == 1000
    assert d["extractor"] == {"name": "loom-reference", "version": "1"}
    formats = {f["format"]: f["options"] for f in d["formats"]}
    assert formats == {
        "markdown": ["encoding"],
        "html": ["encoding"],
        "text": ["encoding"],
        "sql": ["encoding", "sql_dialect"],
        "toml": ["encoding"],
        "csv": ["encoding"],
        "pdf": [],
        "docx": [],
        "pptx": [],
        "xlsx": [],
        "parquet": [],
    }


async def test_an_extraction_runs_in_a_child_and_returns_the_artifact() -> None:
    sql = b"CREATE TABLE t (a Int8) ENGINE = Memory;\nSELECT a FROM t;\n"
    async with _client() as c:
        r = await c.post(
            "/v1/extract",
            params={"format": "sql", "name": "q.sql", "sql_dialect": "clickhouse"},
            content=sql,
            headers=AUTH,
        )
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["schema_version"], d["format"], d["options"]) == (
        1,
        "sql",
        {"sql_dialect": "clickhouse"},
    )
    assert [b["text"] for b in d["blocks"]] == [
        "CREATE TABLE t (a Int8) ENGINE = Memory;",
        "SELECT a FROM t;",
    ]


async def test_a_parquet_file_is_read_in_a_child_under_its_limits() -> None:
    """pyarrow runs in the child as every parser does: its memory, CPU and
    process limits and its socket filter, with one thread."""
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq

    buf = io.BytesIO()
    pq.write_table(pa.table({"k": ["a", "b"], "v": [1, 2]}), buf)
    async with _client() as c:
        r = await c.post(
            "/v1/extract",
            params={"format": "parquet", "name": "t.parquet"},
            content=buf.getvalue(),
            headers=AUTH,
        )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["format"] == "parquet" and d["coverage"]["complete"] is True
    assert [t["rows"] for t in d["tables"]] == [[["a", 1], ["b", 2]]]


@pytest.mark.parametrize(
    ("params", "body", "code"),
    [
        ({"format": "parquet", "name": "a.parquet"}, b"PAR1PAR1", "corrupt"),
        ({"format": "pdf", "name": "a.pdf"}, b"%PDF-1.7", "corrupt"),
        ({"format": "pdf", "name": "a.pdf", "encoding": "utf-8"}, b"%PDF-1.7", "invalid_option"),
        ({"format": "markdown", "name": "a.md", "sql_dialect": "x"}, b"# a", "invalid_option"),
        ({"format": "markdown", "name": "a.md"}, b"%PDF-1.7\n", "format_mismatch"),
        ({"format": "text", "name": "a.txt"}, b"caf\xe9", "encoding"),
        ({"format": "sql", "name": "q.sql", "sql_dialect": "nope"}, b"SELECT 1;", "invalid_option"),
        ({"format": "text", "name": "a.txt"}, b"x" * 2000, "too_large"),
    ],
)
async def test_a_source_it_cannot_extract_is_a_typed_422(
    params: dict[str, str], body: bytes, code: str
) -> None:
    async with _client(max_bytes=1000) as c:
        r = await c.post("/v1/extract", params=params, content=body, headers=AUTH)
    assert (r.status_code, r.json()["error"]["code"]) == (422, code), r.text


def _child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    """Run extractions through a child module whose `extract` is `body`."""
    (tmp_path / "test_child.py").write_text(
        textwrap.dedent(
            """
            import json, os, sys, time
            from loom_extractor import child
            from loom_extractor.source import ExtractionError

            def extract(data, name, options):
            """
        )
        + textwrap.indent(textwrap.dedent(body), "    ")
        + "\nchild.extract = extract\nsys.exit(child.main(sys.argv))\n"
    )
    monkeypatch.setattr(service, "_CHILD_MODULE", "test_child")
    monkeypatch.setattr(service, "_PACKAGE_ROOT", f"{tmp_path}{os.pathsep}{service._PACKAGE_ROOT}")


def _spawned(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The pid of each child the service starts, recorded as it starts it: a
    confined child can leave no file of its own."""
    import asyncio

    pids: list[int] = []
    spawn = asyncio.create_subprocess_exec

    async def recording(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        proc = await spawn(*args, **kwargs)  # type: ignore[arg-type]
        pids.append(proc.pid)
        return proc

    monkeypatch.setattr(service.asyncio, "create_subprocess_exec", recording)
    return pids


async def _extract(**config: object) -> httpx.Response:
    async with _client(**config) as c:
        return await c.post("/v1/extract?format=text&name=a.txt", content=b"x", headers=AUTH)


async def test_an_extraction_past_its_time_is_killed_and_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _child(tmp_path, monkeypatch, "time.sleep(60)")
    r = await _extract(timeout_s=1.0)
    assert (r.status_code, r.json()["error"]["code"]) == (422, "timeout")


async def test_an_extraction_past_its_memory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _child(tmp_path, monkeypatch, "return bytearray(1 << 31)")
    r = await _extract(memory_mb=512)
    assert (r.status_code, r.json()["error"]["code"]) == (422, "resource_limit")


async def test_an_artifact_past_its_bound_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _child(
        tmp_path,
        monkeypatch,
        """
        class Big:
            def to_json(self):
                return b"x" * 300_000
        return Big()
        """,
    )
    r = await _extract(max_artifact_bytes=100_000)
    assert (r.status_code, r.json()["error"]["code"]) == (422, "resource_limit")


async def test_a_child_sees_no_environment_and_cannot_write_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _child(
        tmp_path,
        monkeypatch,
        f"""
        try:
            with open({str(tmp_path / "out")!r}, "w") as f:
                f.write("x")
                f.flush()
            wrote = "yes"
        except OSError:
            wrote = "no"
        raise ExtractionError("corrupt", json.dumps([sorted(os.environ), wrote]))
        """,
    )
    monkeypatch.setenv("LOOM_EXTRACTOR_TOKEN", TOKEN)
    r = await _extract()
    names, wrote = json.loads(r.json()["error"]["message"])
    assert TOKEN not in r.text and "LOOM_EXTRACTOR_TOKEN" not in names
    native = {
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "OMP_THREAD_LIMIT",
        "ARROW_DEFAULT_MEMORY_POOL",
    }
    # macOS sets it in every process it starts: the user id and the text encoding.
    system = {"__CF_USER_TEXT_ENCODING"} if sys.platform == "darwin" else set()
    allowed = {"PYTHONPATH", "PATH", "LC_ALL", "LC_CTYPE", *native, *system}
    assert set(names) <= allowed and wrote == "no"


async def test_a_child_that_crashes_refuses_the_source_as_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry would crash the same way: the source is refused, not the service down."""
    _child(tmp_path, monkeypatch, "raise RuntimeError('bug')")
    r = await _extract()
    assert (r.status_code, r.json()["error"]["code"]) == (422, "corrupt")
    assert r.json()["error"]["message"] == "the parser failed on this file: RuntimeError"


async def test_a_parser_whose_dependency_is_missing_is_a_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken install, not a bad source: every source of that format would fail."""
    _child(tmp_path, monkeypatch, "import sqlglot_missing_from_this_install")
    r = await _extract()
    assert (r.status_code, r.json()["error"]["code"]) == (500, "extractor_error")


async def test_a_child_that_fails_before_its_parser_runs_is_a_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused prctl or a missing import is the service's fault, worth a retry."""
    (tmp_path / "test_child.py").write_text("raise OSError('prctl(PR_SET_DUMPABLE, 0) failed')\n")
    monkeypatch.setattr(service, "_CHILD_MODULE", "test_child")
    monkeypatch.setattr(service, "_PACKAGE_ROOT", f"{tmp_path}{os.pathsep}{service._PACKAGE_ROOT}")
    r = await _extract()
    assert (r.status_code, r.json()["error"]["code"]) == (500, "extractor_error")


def test_the_service_and_the_test_environment_pin_its_parsers_alike() -> None:
    import tomllib

    root = Path(__file__).resolve().parents[2]
    server = tomllib.loads((root / "pyproject.toml").read_text())
    own = tomllib.loads((root / "extractor" / "pyproject.toml").read_text())
    # What the service runs on, not what it parses with, is not in the test extra.
    parsers = [
        d for d in own["project"]["dependencies"] if not d.startswith(("starlette", "uvicorn"))
    ]
    assert parsers == server["project"]["optional-dependencies"]["extractor"]
    # The transcriber's decoder and model runtimes: the image's `stt` extra is what
    # the transcriber tests run on.
    assert (
        own["project"]["optional-dependencies"]["stt"]
        == server["project"]["optional-dependencies"]["transcriber"]
    )


def test_the_image_locks_what_the_tests_ran() -> None:
    """The image installs extractor/uv.lock; these tests run on the root lock. A
    package both hold is at one version in each, so the image runs what passed."""
    import tomllib

    root = Path(__file__).resolve().parents[2]

    def locked(path: Path) -> dict[str, str]:
        return {p["name"]: p["version"] for p in tomllib.loads(path.read_text())["package"]}

    image, tests = locked(root / "extractor" / "uv.lock"), locked(root / "uv.lock")
    image.pop("loom-extractor")
    assert set(image) <= set(tests)
    assert {n: v for n, v in image.items() if tests[n] != v} == {}


async def test_a_child_is_non_dumpable_in_root_with_no_request_on_its_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _child(
        tmp_path,
        monkeypatch,
        """
        import ctypes
        linux = sys.platform == "linux"
        dumpable = ctypes.CDLL(None).prctl(3, 0, 0, 0, 0) if linux else None  # PR_GET_DUMPABLE
        raise ExtractionError("corrupt", json.dumps([dumpable, sys.argv, os.getcwd(), sys.path[0]]))
        """,
    )
    async with _client() as c:
        r = await c.post("/v1/extract?format=text&name=secret-name.txt", content=b"x", headers=AUTH)
    dumpable, argv, cwd, first = json.loads(r.json()["error"]["message"])
    # Without -P, `python -m` would put the working directory ("/") first.
    assert dumpable == (0 if sys.platform == "linux" else None)
    assert cwd == "/" and first == str(tmp_path)
    assert "secret-name" not in json.dumps(argv) and json.loads(argv[1]).keys() == {
        "memory_bytes",
        "cpu_s",
        "ocr",
        "private_dir",
    }


@pytest.mark.skipif(os.getuid() == 0, reason="root reads a non-dumpable process's environ")
@pytest.mark.skipif(sys.platform != "linux", reason="dumpable and /proc are Linux's")
def test_the_service_process_is_non_dumpable(tmp_path: Path) -> None:
    """What `python -m loom_extractor` does first: a process of the same user
    then cannot read its environment, which holds the token."""
    import subprocess
    import sys
    import time

    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from loom_extractor.child import no_dump; no_dump(); import time; time.sleep(30)",
        ],
        env={"PYTHONPATH": service._PACKAGE_ROOT, "LOOM_EXTRACTOR_TOKEN": TOKEN},
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                (Path("/proc") / str(proc.pid) / "environ").read_bytes()
            except PermissionError:
                break
            assert time.monotonic() < deadline, "the process stayed readable"
            time.sleep(0.05)
    finally:
        proc.kill()
        proc.wait()


async def test_a_cancelled_extraction_kills_its_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    _child(tmp_path, monkeypatch, "time.sleep(60)")
    pids = _spawned(monkeypatch)
    config = service.Config(token=TOKEN)
    task = asyncio.create_task(
        service.run_child(config, b"x", {"format": "text", "name": "a", "options": {}})
    )
    for _ in range(200):
        if pids:
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


@pytest.mark.skipif(os.getuid() == 0, reason="the kernel does not hold root to RLIMIT_NPROC")
async def test_a_child_can_start_no_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _child(
        tmp_path,
        monkeypatch,
        """
        try:
            pid = os.fork()
        except OSError as e:
            raise ExtractionError("corrupt", type(e).__name__)
        if pid == 0:
            os._exit(0)
        raise ExtractionError("corrupt", "forked")
        """,
    )
    r = await _extract()
    assert r.json()["error"]["message"] == "BlockingIOError"


# Calls the child's filter refuses beyond the socket families, by architecture:
# io_uring_setup (an io_uring can open a socket), ptrace, process_vm_readv/writev
# and pidfd_getfd, on x86_64 an x32-numbered call (ENOSYS unfiltered), and System V
# IPC, whose keys and ids name another process's segments, semaphores and queues.
# Each takes -1 (an id, pid or descriptor none has) and then zeros (no IPC_CREAT):
# unfiltered, as in the test's host check, a call then fails or does nothing (an
# empty process_vm_readv returns 0) and never answers EPERM, where a real id would
# let shmctl or msgctl remove the user's segment or queue (IPC_RMID is 0) and
# msgrcv wait for a message.
_SYSV = (
    "shmget",
    "shmat",
    "shmctl",
    "semget",
    "semop",
    "semctl",
    "semtimedop",
    "msgget",
    "msgsnd",
    "msgrcv",
    "msgctl",
)
_PROBES = {
    "x86_64": {
        "io_uring": 425,
        "ptrace": 101,
        "vm_readv": 310,
        "vm_writev": 311,
        "pidfd_getfd": 438,
        "x32": 0x40000000 | 39,  # the x32 ABI's getpid, numbered past the filter's checks
        **dict(zip(_SYSV, (29, 30, 31, 64, 65, 66, 220, 68, 69, 70, 71), strict=True)),
    },
    "aarch64": {
        "io_uring": 425,
        "ptrace": 117,
        "vm_readv": 270,
        "vm_writev": 271,
        "pidfd_getfd": 438,
        **dict(zip(_SYSV, (194, 196, 195, 190, 193, 191, 192, 186, 189, 188, 187), strict=True)),
    },
}


@pytest.mark.skipif(
    sys.platform != "linux", reason="the socket filter is Linux's; see the macOS test below"
)
async def test_a_child_can_open_no_socket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The service's network may hold the Loom server (an unauthenticated one, on
    a laptop): a taken-over extraction reaches no address on it or beyond."""
    body = """
        import ctypes, errno, platform, socket
        refused = []
        for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
            try:
                socket.socket(family)
            except PermissionError:
                refused.append(family.name)
        try:
            socket.socketpair()
        except PermissionError:
            refused.append("pair")
        libc = ctypes.CDLL(None, use_errno=True)
        probes = PROBES[platform.machine()]
        for name, nr in probes.items():
            args = ctypes.c_long(-1), *[ctypes.c_long(0)] * 5
            if libc.syscall(nr, *args) == -1 and ctypes.get_errno() == errno.EPERM:
                refused.append(name)
        raise ExtractionError("corrupt", " ".join(refused))
        """
    _child(tmp_path, monkeypatch, body.replace("PROBES", repr(_PROBES)))
    r = await _extract()
    import ctypes
    import errno

    # A call the host refuses itself (a container's seccomp profile, a hardened
    # kernel) would pass the probe without the filter, so it is not counted.
    libc = ctypes.CDLL(None, use_errno=True)
    probes = _PROBES[platform.machine()]
    args = ctypes.c_long(-1), *[ctypes.c_long(0)] * 5
    host = {
        n
        for n, nr in probes.items()
        if libc.syscall(nr, *args) == -1 and ctypes.get_errno() == errno.EPERM
    }
    refused = r.json()["error"]["message"].split()
    assert refused[:4] == ["AF_INET", "AF_INET6", "AF_UNIX", "pair"]
    assert set(probes) - host <= set(refused), refused


def test_a_machine_with_no_socket_filter_refuses_to_extract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loom_extractor import child

    monkeypatch.setattr(child.platform, "machine", lambda: "riscv64")
    with pytest.raises(OSError, match="no socket filter for riscv64"):
        child.no_sockets()
    monkeypatch.setattr(child.sys, "platform", "unsupported")
    with pytest.raises(OSError, match="no confinement for unsupported"):
        child.confine()


@pytest.mark.parametrize(
    ("machine", "arch", "forks", "clone"),
    [("x86_64", 0xC000003E, (57, 58), 56), ("aarch64", 0xC00000B7, (), 220)],
)
def test_the_threads_only_filter_allows_a_thread_and_refuses_a_process(
    machine: str, arch: int, forks: tuple[int, ...], clone: int
) -> None:
    """The transcriber's model process: it may start threads, and no process."""
    from loom_extractor import child
    from tests.fixtures.bpf import run_bpf

    program = child.filter_program(machine, threads_only=True)
    eperm = 0x00050000 | 1
    for nr in forks:
        assert run_bpf(program, arch, nr) == eperm
    fork_flags = 0x01200011  # CLONE_CHILD_SETTID | CLONE_CHILD_CLEARTID | SIGCHLD
    thread_flags = 0x003D0F00  # what glibc's pthread_create passes, CLONE_THREAD among them
    assert run_bpf(program, arch, clone, fork_flags) == eperm
    assert run_bpf(program, arch, clone, thread_flags) == 0x7FFF0000
    assert run_bpf(program, arch, 435) == 0x00050000 | 38  # clone3: ENOSYS
    socket = {"x86_64": 41, "aarch64": 198}[machine]
    assert run_bpf(program, arch, socket) == eperm
    # Without threads_only, a process may still be started (the document children's
    # own limit, RLIMIT_NPROC, refuses it).
    plain = child.filter_program(machine)
    assert run_bpf(plain, arch, clone, fork_flags) == 0x7FFF0000
    assert run_bpf(plain, arch, socket) == eperm


@pytest.mark.skipif(sys.platform != "darwin", reason="the Seatbelt profile is macOS's")
async def test_a_macos_child_reaches_no_address_runs_no_program_and_reads_no_home_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the socket filter, no-new-privileges and the service user's empty home
    hold on Linux: a taken-over extraction connects to nothing (the Loom server
    on 127.0.0.1 included), runs no program, reads none of the user's files (in
    the home directory or not), signals no other process and reads no other
    process's environment (the service's, which holds its token). The same holds
    through the data volume's own path to the home directory, on the other volumes
    under /System/Volumes, in /usr/local outside Homebrew's software, and for
    another process's POSIX or System V shared memory (by key or by id)."""
    import _posixshmem  # type: ignore[import-not-found]
    import ctypes
    import socket
    import tempfile

    libc = ctypes.CDLL(None, use_errno=True)
    shm = f"/loom-test-{os.getpid()}"
    os.close(_posixshmem.shm_open(shm, os.O_CREAT | os.O_RDWR, 0o600))
    sysv_key = 0x10C00000 | os.getpid() & 0xFFFF
    sysv = libc.shmget(sysv_key, 4096, 0o1000 | 0o600)  # IPC_CREAT
    assert sysv >= 0
    with (
        socket.create_server(("127.0.0.1", 0)) as tcp,
        tempfile.TemporaryDirectory(dir="/tmp") as short,  # a socket path's length limit
        socket.socket(socket.AF_UNIX) as unix,
        tempfile.NamedTemporaryFile("w") as temporary,  # in $TMPDIR, outside the home directory
    ):
        unix.bind(f"{short}/s")
        unix.listen()
        port = tcp.getsockname()[1]
        _child(
            tmp_path,
            monkeypatch,
            f"""
            import pwd, socket
            refused = []
            def attempt(name, call):
                try:
                    call()
                except PermissionError:
                    refused.append(name)
            attempt("tcp", lambda: socket.create_connection(("127.0.0.1", {port}), timeout=5))
            attempt("unix", lambda: socket.socket(socket.AF_UNIX).connect({short!r} + "/s"))
            attempt("udp", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(
                b"x", ("127.0.0.1", {port})))
            attempt("listen", lambda: socket.create_server(("127.0.0.1", 0)))
            attempt("home", lambda: os.listdir(pwd.getpwuid(os.getuid()).pw_dir))
            attempt("temporary", lambda: open({temporary.name!r}).read())
            attempt("exec", lambda: os.execv("/usr/bin/true", ["true"]))
            attempt("signal", lambda: os.kill(os.getppid(), 0))
            def environment():
                # The service's arguments and environment (its token), as `ps -E` reads them.
                import ctypes
                libc = ctypes.CDLL(None, use_errno=True)
                mib = (ctypes.c_int * 3)(1, 49, os.getppid())  # CTL_KERN, KERN_PROCARGS2
                size = ctypes.c_size_t(1 << 20)
                buf = ctypes.create_string_buffer(size.value)
                if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
                    raise OSError(ctypes.get_errno(), "kern.procargs2")
            attempt("environment", environment)
            home = pwd.getpwuid(os.getuid()).pw_dir
            attempt("data-volume", lambda: os.listdir("/System/Volumes/Data" + home))
            attempt("volumes", lambda: os.listdir("/System/Volumes"))
            if os.path.isdir("/usr/local"):
                attempt("usr-local", lambda: os.listdir("/usr/local"))
            else:
                refused.append("usr-local")
            import _posixshmem
            attempt("posix-shm", lambda: os.close(_posixshmem.shm_open({shm!r}, os.O_RDONLY, 0)))
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            libc.shmat.restype = ctypes.c_void_p
            def system_v():
                if libc.shmget({sysv_key}, 0, 0) < 0:
                    raise OSError(ctypes.get_errno(), "shmget")
            def system_v_id():
                if libc.shmat({sysv}, None, 0) in (None, 2**64 - 1):  # (void *) -1
                    raise OSError(ctypes.get_errno(), "shmat")
            attempt("sysv-shm", system_v)
            attempt("sysv-id", system_v_id)
            raise ExtractionError("corrupt", " ".join(refused))
            """,
        )
        try:
            r = await _extract()
        finally:
            _posixshmem.shm_unlink(shm)
            libc.shmctl(sysv, 0, None)  # IPC_RMID
    assert r.json()["error"]["message"].split() == [
        "tcp",
        "unix",
        "udp",
        "listen",
        "home",
        "temporary",
        "exec",
        "signal",
        "environment",
        "data-volume",
        "volumes",
        "usr-local",
        "posix-shm",
        "sysv-shm",
        "sysv-id",
    ], r.text


_READS = """
    import importlib, pwd
    found = []
    def attempt(name, call):
        try:
            call()
            found.append(name + ":read")
        except PermissionError:
            found.append(name + ":refused")
    attempt("key", lambda: open(PRIVATE + "/loom.key").read())
    attempt("listing", lambda: os.listdir(PRIVATE))
    attempt("home", lambda: os.listdir(pwd.getpwuid(os.getuid()).pw_dir))
    attempt("temporary", lambda: open(TEMPORARY).read())
    attempt("hosts", lambda: open("/etc/hosts").read())
    attempt("import", lambda: importlib.import_module("pypdf"))
    raise ExtractionError("corrupt", " ".join(found))
    """


def _key_in(directory: str) -> None:
    Path(directory, "loom.key").write_text("k" * 64)


@pytest.mark.skipif(
    sys.platform not in ("darwin", "linux") or importlib.util.find_spec("pypdf") is None,
    reason="Seatbelt is macOS's and Landlock Linux's; the parsers are installed",
)
async def test_a_child_reads_no_file_in_the_private_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A supervisor runs the extractor as the user, with its key in the data directory:
    a taken-over extraction reads neither, wherever that directory is (here outside
    the home directory), and still loads what it parses with."""
    from loom_extractor import child

    if sys.platform == "linux" and child.landlock_abi() < 1:
        pytest.skip("this kernel has no Landlock, which the service then refuses to run without")
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as private,
        tempfile.NamedTemporaryFile("w") as temporary,
    ):
        _key_in(private)
        body = _READS.replace("PRIVATE", repr(private)).replace("TEMPORARY", repr(temporary.name))
        _child(tmp_path, monkeypatch, body)
        r = await _extract(private_dir=private)
    assert r.json()["error"]["message"].split() == [
        "key:refused",
        "listing:refused",
        "home:refused",
        "temporary:refused",
        "hosts:read",
        "import:read",
    ], r.text


@pytest.mark.skipif(sys.platform != "darwin", reason="the Seatbelt profile is macOS's")
async def test_a_macos_child_reads_no_file_in_a_private_directory_inside_a_root_it_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The private directory's deny comes last in the profile, so a root the child
    may read that holds it (here a directory added to the system's) leaves it closed
    while the rest of that root stays readable."""
    with tempfile.TemporaryDirectory(dir="/private/tmp") as root:  # /tmp, resolved
        private = f"{root}/data"
        os.mkdir(private)
        _key_in(private)
        _key_in(root)
        (tmp_path / "test_child.py").write_text(
            textwrap.dedent(
                f"""
                import os, sys
                from loom_extractor import child
                from loom_extractor.source import ExtractionError

                child.MACOS_READS = (*child.MACOS_READS, {root!r})

                def extract(data, name, options):
                    found = []
                    for name, call in (
                        ("open", lambda: open({root!r} + "/loom.key").read()),
                        ("key", lambda: open({private!r} + "/loom.key").read()),
                        ("listing", lambda: os.listdir({private!r})),
                    ):
                        try:
                            call()
                            found.append(name + ":read")
                        except PermissionError:
                            found.append(name + ":refused")
                    raise ExtractionError("corrupt", " ".join(found))

                child.extract = extract
                sys.exit(child.main(sys.argv))
                """
            )
        )
        monkeypatch.setattr(service, "_CHILD_MODULE", "test_child")
        monkeypatch.setattr(
            service, "_PACKAGE_ROOT", f"{tmp_path}{os.pathsep}{service._PACKAGE_ROOT}"
        )
        r = await _extract(private_dir=private)
    assert r.json()["error"]["message"].split() == [
        "open:read",
        "key:refused",
        "listing:refused",
    ], r.text


@pytest.mark.skipif(sys.platform != "linux", reason="Landlock is Linux's")
async def test_a_linux_child_with_a_private_directory_reads_no_shared_memory_or_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Landlock allowlist names the devices a child reads, not /dev: another
    process's POSIX shared memory under /dev/shm and the user's terminals stay
    closed, while /dev/null and the random devices read. The socket filter refuses
    System V shared memory (by key or by id), and on a kernel with Landlock's signal
    scope (ABI 6) no signal reaches a process outside the child, the service's own."""
    import ctypes

    from loom_extractor import child

    abi = child.landlock_abi()
    if abi < 1:
        pytest.skip("this kernel has no Landlock, which the service then refuses to run without")
    leader, follower = os.openpty()  # a terminal of this user's
    terminal = os.ttyname(follower)
    shm = f"/dev/shm/loom-test-{os.getpid()}"
    os.close(os.open(shm, os.O_CREAT | os.O_WRONLY, 0o600))
    libc = ctypes.CDLL(None, use_errno=True)
    sysv_key = 0x10C00000 | os.getpid() & 0xFFFF
    sysv = libc.shmget(sysv_key, 4096, 0o1000 | 0o600)  # IPC_CREAT
    assert sysv >= 0
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as private:
            _child(
                tmp_path,
                monkeypatch,
                f"""
                import ctypes
                libc = ctypes.CDLL(None, use_errno=True)
                libc.shmat.restype = ctypes.c_void_p
                def ipc(result):
                    if result in (-1, None, 2**64 - 1):
                        raise OSError(ctypes.get_errno(), "System V IPC")
                found = []
                for name, call in (
                    ("shm", lambda: open({shm!r}).read()),
                    ("shm-listing", lambda: os.listdir("/dev/shm")),
                    ("terminal", lambda: os.close(os.open({terminal!r}, os.O_RDONLY | os.O_NOCTTY))),
                    ("null", lambda: open("/dev/null", "wb").write(b"x")),
                    ("urandom", lambda: open("/dev/urandom", "rb").read(1)),
                    ("sysv-key", lambda: ipc(libc.shmget({sysv_key}, 0, 0))),
                    ("sysv-id", lambda: ipc(libc.shmat({sysv}, None, 0))),
                    ("signal", lambda: os.kill(os.getppid(), 0)),
                    ("self", lambda: os.kill(os.getpid(), 0)),
                ):
                    try:
                        call()
                        found.append(name + ":read")
                    except PermissionError:
                        found.append(name + ":refused")
                raise ExtractionError("corrupt", " ".join(found))
                """,
            )
            r = await _extract(private_dir=private)
    finally:
        os.unlink(shm)
        os.close(leader)
        os.close(follower)
        libc.shmctl(sysv, 0, None)  # IPC_RMID
    assert r.json()["error"]["message"].split() == [
        "shm:refused",
        "shm-listing:refused",
        "terminal:refused",
        "null:read",
        "urandom:read",
        "sysv-key:refused",
        "sysv-id:refused",
        "signal:refused" if abi >= 6 else "signal:read",
        "self:read",
    ], r.text


@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_the_roots_a_child_reads_leave_out_a_checkout_and_what_holds_the_private_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, system: str
) -> None:
    from loom_extractor import child

    checkout, package, private = tmp_path / "checkout", tmp_path / "pkg", tmp_path / "data"
    for d in (checkout, package, private / "inner"):
        d.mkdir(parents=True)
    # An editable install puts its checkout on sys.path; the service names the package.
    monkeypatch.setattr(child.sys, "path", [str(checkout), *child.sys.path])
    monkeypatch.setattr(child.sys, "platform", system)
    monkeypatch.setenv("PYTHONPATH", f"{package}{os.pathsep}{tmp_path}{os.pathsep}{private}/inner")
    roots = child.read_roots(str(private))
    assert str(package.resolve()) in roots and str(checkout.resolve()) not in roots
    # tmp_path holds the private directory: Landlock has no deny rule, so on Linux that
    # root would open the private data, while macOS denies the private directory last
    # and keeps the rest of the root readable. {private}/inner lies inside it.
    assert (str(tmp_path.resolve()) in roots) == (system == "darwin")
    assert str((private / "inner").resolve()) not in roots
    home = os.path.realpath(os.path.expanduser("~"))
    assert all(os.path.commonpath([r, home]) != r for r in roots)
    profile = child.seatbelt_profile(str(private))
    assert profile.rstrip().endswith(f'(deny file-read* (subpath "{private.resolve()}"))')


def test_a_macos_child_with_no_root_of_its_own_still_reads_only_the_system(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The interpreter, its environment and the package can all sit inside the private
    directory, so no root is left: the profile's read allow then holds the system's
    directories alone, never an unfiltered allow that would open every file."""
    from loom_extractor import child

    monkeypatch.setattr(child, "read_roots", lambda private="": [])
    profile = child.seatbelt_profile(str(tmp_path))
    allows = [line for line in profile.splitlines() if line.startswith("(allow file-read")]
    assert allows and all("(subpath " in a or "(literal " in a for a in allows), allows
    assert '(allow file-read* (subpath "/System/Library")' in profile


def test_a_macos_child_follows_the_links_python_names_its_interpreter_by(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """uv names an interpreter through a link to the installed version, and Seatbelt
    follows a link only when it may read the link's metadata: without that, every
    module the child imports once confined is missing. The profile reads the version's
    directory and the metadata of each link on the way, a link to a link and a link
    above one included, each at the path the kernel reads it from, and nothing else."""
    import re

    from loom_extractor import child

    real = tmp_path / "real"
    installed = real / "cpython-3.12.4"
    (installed / "lib").mkdir(parents=True)
    (real / "version").symlink_to(installed)
    (real / "cpython-3.12").symlink_to(real / "version")
    (tmp_path / "outer").symlink_to(real)
    named = tmp_path / "outer" / "cpython-3.12"
    monkeypatch.setattr(child, "_prefixes", lambda: [str(named)])
    monkeypatch.setattr(child, "_module_paths", lambda _pythonpath: [str(named / "lib")])
    monkeypatch.setattr(child.sys, "platform", "darwin")
    profile = child.seatbelt_profile()
    [metadata] = [line for line in profile.splitlines() if "file-read-metadata" in line]
    root = tmp_path.resolve()
    literals = set(re.findall(r'\(literal "([^"]+)"\)', metadata))
    links = {
        str(root / "outer"),
        str(root / "real" / "cpython-3.12"),
        str(root / "real" / "version"),
    }
    assert literals - {"/", "/etc", "/var", "/tmp"} == links
    assert f'(subpath "{installed.resolve()}")' in profile
    assert f'"{root}"' not in profile and f'"{root / "real"}"' not in profile


def test_a_link_whose_target_climbs_out_of_another_link_names_that_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The kernel follows `sub` before `..`, so `sub/../v` reads from beside where
    `sub` leads: the walk keeps `sub` rather than collapsing it away."""
    from loom_extractor import child

    (tmp_path / "elsewhere" / "deep").mkdir(parents=True)
    (tmp_path / "elsewhere" / "v").mkdir()
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "sub").symlink_to(tmp_path / "elsewhere" / "deep")
    (tmp_path / "real" / "named").symlink_to("sub/../v")
    named = str(tmp_path / "real" / "named")
    roots = [os.path.realpath(named)]
    assert roots == [str((tmp_path / "elsewhere" / "v").resolve())]
    monkeypatch.setattr(child, "_named_paths", lambda _pythonpath: [named])
    links = set(child.root_links(roots))
    root = tmp_path.resolve()
    assert links - {"/etc", "/var", "/tmp"} == {
        str(root / "real" / "named"),
        str(root / "real" / "sub"),
    }


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS's")
def test_the_macos_start_check_imports_python_under_the_profile(tmp_path: Path) -> None:
    """The service starts where a confined child imports a module it has not loaded,
    though the frozen `os` module's source cannot be read (a stdlib shipped without
    sources has none), and refuses where the profile closes Python's own library."""
    import sysconfig

    from loom_extractor import __main__ as entry

    entry.refuse_unsandboxed(str(tmp_path))
    entry.refuse_unsandboxed(os.path.realpath(os.__file__))
    stdlib = os.path.realpath(sysconfig.get_paths()["stdlib"])
    with pytest.raises(SystemExit, match="none could extract"):
        entry.refuse_unsandboxed(stdlib)


def test_the_macos_profile_opens_no_data_under_usr_local_or_the_system_volumes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """/usr/local holds an Intel Mac's Homebrew data (var, etc) beside its software,
    and /System holds the other volumes: the profile allows only the system's
    libraries and data and Homebrew's installed software there."""
    import re

    from loom_extractor import child

    monkeypatch.setattr(child, "read_roots", lambda private="": [])
    subpaths = re.findall(r'\(subpath "([^"]+)"\)', child.seatbelt_profile(str(tmp_path)))
    assert "/usr" not in subpaths and "/System" not in subpaths, subpaths
    for data in (
        "/usr/local/var/postgres",
        "/usr/local/etc",
        "/opt/homebrew/var",
        "/System/Volumes",
    ):
        assert not any(os.path.commonpath([s, data]) == s for s in subpaths), (data, subpaths)
    assert "/usr/local/Cellar" in subpaths and "/usr/local/opt" in subpaths


def test_a_private_directory_needs_a_kernel_that_confines_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loom_extractor import __main__ as entry

    config = service.Config.from_env(
        {"LOOM_EXTRACTOR_TOKEN": TOKEN, "LOOM_EXTRACTOR_PRIVATE_DIR": "/data/loom"}
    )
    assert config.private_dir == "/data/loom"
    with pytest.raises(SystemExit, match="must be an absolute path"):
        service.Config.from_env(
            {"LOOM_EXTRACTOR_TOKEN": TOKEN, "LOOM_EXTRACTOR_PRIVATE_DIR": "data/loom"}
        )
    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(entry, "landlock_abi", lambda: 0)
    with pytest.raises(SystemExit, match="LOOM_EXTRACTOR_PRIVATE_DIR needs Landlock"):
        entry.refuse_unconfinable(config)
    entry.refuse_unconfinable(service.Config(token=TOKEN))  # the image sets none
    monkeypatch.setattr(entry, "landlock_abi", lambda: 1)
    entry.refuse_unconfinable(config)


@pytest.mark.parametrize("private", ["/etc/loom", "/usr/share/loom", "/usr", "/"])
def test_a_private_directory_that_overlaps_what_every_linux_child_reads_refuses_the_start(
    monkeypatch: pytest.MonkeyPatch, private: str
) -> None:
    """Landlock only allows, so a private directory under a directory every child
    reads (or holding one) would stay readable: the service does not start."""
    from loom_extractor import __main__ as entry

    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(entry, "landlock_abi", lambda: 1)
    monkeypatch.setattr(entry, "import_roots", lambda pythonpath: set())  # its own test
    with pytest.raises(SystemExit, match="LOOM_EXTRACTOR_PRIVATE_DIR .* overlaps /"):
        entry.refuse_unconfinable(service.Config(token=TOKEN, private_dir=private))
    entry.refuse_unconfinable(service.Config(token=TOKEN, private_dir="/srv/loom"))


@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_a_private_directory_that_holds_what_python_loads_refuses_the_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, system: str
) -> None:
    """A child loads the standard library, site-packages and this package as it
    parses, and could not under a private directory that holds them (Homebrew's
    prefix, with its Python): the service does not start."""
    from loom_extractor import __main__ as entry

    holders = [os.path.dirname(service._PACKAGE_ROOT), os.path.realpath(sys.prefix)]
    monkeypatch.setattr(entry.sys, "platform", system)
    monkeypatch.setattr(entry, "landlock_abi", lambda: 1)
    monkeypatch.setattr(entry, "refuse_unsandboxed", lambda private: None)
    monkeypatch.setattr(entry, "LINUX_READS", ())  # sys.prefix may be under /usr
    for private in holders:
        with pytest.raises(SystemExit, match="holds .*, which every extraction loads Python from"):
            entry.refuse_unconfinable(service.Config(token=TOKEN, private_dir=private))
    entry.refuse_unconfinable(service.Config(token=TOKEN, private_dir=str(tmp_path)))


@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_a_private_directory_inside_what_python_loads_refuses_a_linux_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, system: str
) -> None:
    """Landlock only allows, so a Linux child reads no root that holds the private
    directory, and one inside site-packages, the standard library or the package
    would leave the child unable to import its parsers: that service does not
    start. A macOS child reads the rest of such a root, as its profile denies the
    private directory last."""
    import site
    import sysconfig

    from loom_extractor import __main__ as entry
    from loom_extractor import child

    roots = [site.getsitepackages()[0], sysconfig.get_path("stdlib"), service._PACKAGE_ROOT]
    monkeypatch.setattr(entry.sys, "platform", system)
    monkeypatch.setattr(entry, "landlock_abi", lambda: 1)
    monkeypatch.setattr(entry, "refuse_unsandboxed", lambda private: None)
    monkeypatch.setattr(entry, "LINUX_READS", ())  # the standard library may be under /usr
    for root in roots:
        config = service.Config(token=TOKEN, private_dir=os.path.join(root, "loom-private"))
        if system == "linux":
            with pytest.raises(SystemExit, match="lies inside .*, which every extraction loads"):
                entry.refuse_unconfinable(config)
        else:
            entry.refuse_unconfinable(config)
    entry.refuse_unconfinable(service.Config(token=TOKEN, private_dir=str(tmp_path)))
    # A prefix is no module directory: a venv's private data beside its lib/ is read by
    # no import, so the child keeps its site-packages and the start goes ahead.
    venv = tmp_path / "venv"
    (venv / "private").mkdir(parents=True)
    monkeypatch.setattr(child, "_prefixes", lambda: [str(venv)])
    entry.refuse_unconfinable(service.Config(token=TOKEN, private_dir=str(venv / "private")))


def test_a_macos_service_whose_children_cannot_apply_the_profile_does_not_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The start applies the profile in a throwaway child: one that fails (here a
    `child.sandbox` that refuses, as sandbox_init does on a rule the system does
    not know) refuses the start with why."""
    from loom_extractor import __main__ as entry

    package = tmp_path / "loom_extractor"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "child.py").write_text(
        "def sandbox(private):\n    raise OSError('sandbox_init failed: unbound variable')\n"
    )
    on_macos, real = sys.platform == "darwin", service._PACKAGE_ROOT
    monkeypatch.setattr(entry.sys, "platform", "darwin")
    monkeypatch.setattr(service, "_PACKAGE_ROOT", str(tmp_path))
    with pytest.raises(SystemExit, match="cannot apply the Seatbelt profile.*unbound variable"):
        entry.refuse_unconfinable(service.Config(token=TOKEN))
    if on_macos:
        monkeypatch.setattr(service, "_PACKAGE_ROOT", real)
        entry.refuse_unconfinable(service.Config(token=TOKEN, private_dir=str(tmp_path)))


_SCOPE = {
    "type": "http",
    "asgi": {"version": "3.0"},
    "http_version": "1.1",
    "method": "POST",
    "path": "/v1/extract",
    "raw_path": b"/v1/extract",
    "query_string": b"format=text&name=a.txt",
    "headers": [(b"authorization", AUTH["Authorization"].encode())],
    "client": ("127.0.0.1", 1),
    "server": ("x", 80),
    "scheme": "http",
    "root_path": "",
}


async def test_a_caller_that_disconnects_has_its_child_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    _child(tmp_path, monkeypatch, "time.sleep(60)")
    pids = _spawned(monkeypatch)
    app = service.create_app(service.Config(token=TOKEN))
    started = asyncio.Event()
    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        if not started.is_set():
            started.set()
            return {"type": "http.request", "body": b"x", "more_body": False}
        for _ in range(600):  # until the child has started
            if pids:
                break
            await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    await asyncio.wait_for(app(_SCOPE, receive, send), 30)
    (pid,) = pids
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert sent[0]["status"] == 499


async def test_a_cancelled_handler_stops_its_child_before_it_frees_the_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    _child(tmp_path, monkeypatch, "time.sleep(60)")
    pids = _spawned(monkeypatch)
    app = service.create_app(service.Config(token=TOKEN))
    body = [{"type": "http.request", "body": b"x", "more_body": False}]

    async def receive() -> dict[str, object]:
        if body:
            return body.pop()
        await asyncio.Event().wait()  # the caller stays
        return {}

    async def send(message: dict[str, object]) -> None:
        pass

    handler = asyncio.create_task(app(_SCOPE, receive, send))
    for _ in range(600):
        if pids:
            break
        await asyncio.sleep(0.05)
    handler.cancel()
    with pytest.raises(asyncio.CancelledError):
        await handler
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


async def test_a_handler_cancelled_while_it_reaps_a_gone_callers_child_stays_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    reaping = asyncio.Event()

    async def slow_reap(*args: object) -> bytes:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            reaping.set()
            await asyncio.sleep(0.5)  # the reap the handler's own cancel then interrupts
            raise
        return b""

    monkeypatch.setattr(service, "run_child", slow_reap)
    app = service.create_app(service.Config(token=TOKEN))
    messages = [
        {"type": "http.disconnect"},
        {"type": "http.request", "body": b"x", "more_body": False},
    ]
    sent: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        return messages.pop()

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    handler = asyncio.create_task(app(_SCOPE, receive, send))
    await asyncio.wait_for(reaping.wait(), 10)
    handler.cancel()
    with pytest.raises(asyncio.CancelledError):
        await handler
    assert not sent, "no 499 for a handler that was itself cancelled"


@pytest.mark.parametrize("cause", ["private-title-one", "different-private-title"])
async def test_unexpected_request_faults_return_a_code_without_escaping_to_server_logs(
    cause: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(*args: object) -> bytes:
        raise OSError(cause)

    monkeypatch.setattr(service, "run_child", broken)
    with caplog.at_level("DEBUG", logger="loom_extractor"):
        response = await _extract()
    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "extractor_error", "message": "the extraction failed"}
    }
    assert not [r for r in caplog.records if r.name.startswith("loom_extractor")]


async def test_child_stderr_is_drained_without_a_request_log_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "test_child.py").write_text(
        "import sys\nsys.stderr.write('private document bytes\\n')\nsys.exit(7)\n"
    )
    monkeypatch.setattr(service, "_CHILD_MODULE", "test_child")
    monkeypatch.setattr(service, "_PACKAGE_ROOT", f"{tmp_path}{os.pathsep}{service._PACKAGE_ROOT}")
    with caplog.at_level("DEBUG", logger="loom_extractor"):
        response = await _extract()
    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "extractor_error", "message": "the extraction failed"}
    }
    assert not [r for r in caplog.records if r.name.startswith("loom_extractor")]


def test_service_entrypoint_disables_request_access_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loom_extractor import __main__ as entry

    monkeypatch.setenv("LOOM_EXTRACTOR_TOKEN", TOKEN)
    for name in ("refuse_root", "refuse_unfiltered_machine", "no_new_privileges", "no_dump"):
        monkeypatch.setattr(entry, name, lambda: None)
    monkeypatch.setattr(entry, "check_ocr", lambda config, env: None)
    started: dict[str, object] = {}

    def run(app: object, **kwargs: object) -> None:
        started.update(kwargs)

    monkeypatch.setattr(entry.uvicorn, "run", run)
    entry.main()
    assert started["access_log"] is False


def test_a_windows_parser_refuses_to_start_if_it_can_read_lite_data(tmp_path: Path) -> None:
    from loom_extractor import child

    with pytest.raises(OSError, match="private directory"):
        child._probe(str(tmp_path))


async def test_windows_extraction_requires_a_checked_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service.sys, "platform", "win32")
    with pytest.raises(RuntimeError, match="isolation check"):
        await service.run_child(service.Config(token=TOKEN), b"", {})


def test_windows_probe_requires_writable_profile_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from loom_extractor import child

    temp = tmp_path / "Temp"
    monkeypatch.setenv("TEMP", str(temp))
    with pytest.raises(FileNotFoundError):
        child._probe("")
    temp.mkdir()
    assert child._probe("") == 0
    assert not list(temp.iterdir())


async def test_a_job_limit_is_a_typed_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _child(tmp_path, monkeypatch, "sys.exit(child.EXIT_RESOURCE_LIMIT)")
    r = await _extract()
    assert (r.status_code, r.json()["error"]["code"]) == (422, "resource_limit")


async def test_windows_extraction_helper_has_no_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    runtime = SimpleNamespace(
        command=lambda root, limits: ["python.exe"], environment=lambda root: {}
    )
    monkeypatch.setitem(sys.modules, "loom_extractor.windows_runtime", runtime)
    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(service.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    launch = AsyncMock(side_effect=OSError("end probe"))
    monkeypatch.setattr(service.asyncio, "create_subprocess_exec", launch)
    with pytest.raises(OSError, match="end probe"):
        await service.run_child(service.Config(token=TOKEN, windows_runtime=tmp_path), b"", {})
    assert launch.call_args.kwargs["creationflags"] == 0x08000000
