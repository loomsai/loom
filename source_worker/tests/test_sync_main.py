"""The `loom-source-sync` entry point: its settings, its `--check`, its loop and how it
stops."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import table_fakes
from loom_source_worker import service_backend, sync, sync_main
from loom_source_worker._startup import StartupError
from loom_source_worker.loom_client import ClaimLost, HttpLoom, LoomError, LoomOps, OpsUnavailable
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits
from loom_source_worker.sync_main import parse_settings, serve, stop_on_signals
from turn_fakes import Loom, Pages, over_http, refusal

_PAGES = {"reader": "pages", "documents": {"a": "text a", "b": "text b"}}


@pytest.fixture(autouse=True)
def _process_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """What `main` sets for its process is put back: the umask and the log level."""
    monkeypatch.setattr(sync, "_unavailable_logged_at", None)
    monkeypatch.setattr(sync, "_claim_failed_logged_at", {})
    package = logging.getLogger("loom_source_worker")
    level, umask = package.level, os.umask(0)
    os.umask(umask)
    yield
    os.umask(umask)
    package.setLevel(level)


def _settings(tmp_path: Path, **changed: Any) -> dict[str, Any]:
    profiles = tmp_path / "profiles"
    profiles.mkdir(exist_ok=True)
    return {
        "loom_origin": "https://loom.example",
        "loom_token_file": str(tmp_path / "loom-token"),
        "org": "acme",
        "profiles_dir": str(profiles),
        **changed,
    }


def _run_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, settings: dict[str, Any], *arguments: str
) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps(settings))
    monkeypatch.setenv(sync_main.CONFIG_VARIABLE, str(config))
    monkeypatch.setattr(sys, "argv", ["loom-source-sync", *arguments])
    sync_main.main()


def test_an_unknown_settings_key_stops_the_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when settings with an unknown or repeated key, a Loom origin that is not
    https, a poll interval outside 15 to 3600 or a relative path start the process, or
    the refusal repeats a value."""
    good = _settings(tmp_path)
    parsed = parse_settings(json.dumps(good).encode())
    assert (parsed.poll_seconds, parsed.documents_per_turn, parsed.loom_ca_file) == (60, 40, None)
    for changed in (
        {"loom_tokenfile": "/run/token"},
        {"loom_origin": "http://loom.example"},
        {"loom_origin": "https://loom.example/v1"},
        {"poll_seconds": 14},
        {"poll_seconds": 3601},
        {"poll_seconds": "60"},
        {"documents_per_turn": 0},
        {"profiles_dir": "profiles"},
        {"loom_ca_file": "ca.pem"},
        {"org": ""},
    ):
        with pytest.raises(StartupError, match="^invalid sync settings$"):
            parse_settings(json.dumps({**good, **changed}).encode())
    with pytest.raises(StartupError, match="^invalid sync settings$"):
        parse_settings(json.dumps(good).encode()[:-1] + b', "org": "other"}')

    with pytest.raises(SystemExit) as stopped:
        _run_main(monkeypatch, tmp_path, {**good, "secret_setting": "hunter2"})
    assert stopped.value.code == "loom-source-sync: invalid sync settings"


def test_a_profile_digest_is_canonical_and_check_prints_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when two spellings of one profile have two digests, when a changed value
    keeps the digest, or when `--check` prints anything but each file's digest, sends a
    request or needs the token file."""
    spelled = b'{"reader": "pages",\n  "documents": {"b": "text b", "a": "text a"}}'
    profile = parse_profile(json.dumps(_PAGES).encode())
    assert parse_profile(spelled).digest == profile.digest
    other = parse_profile(json.dumps({**_PAGES, "documents": {"a": "text A"}}).encode())
    assert len({profile.digest, other.digest}) == 2 and len(profile.digest) == 64

    settings = _settings(tmp_path)
    (tmp_path / "profiles" / "wiki.json").write_bytes(spelled)
    (tmp_path / "profiles" / "feeds.json").write_text('{"reader": "feeds"}')
    monkeypatch.setitem(service_backend.READERS, "pages", Pages)
    _run_main(monkeypatch, tmp_path, settings, "--check")

    feeds = parse_profile(b'{"reader": "feeds"}').digest
    assert capsys.readouterr().out == f"{feeds}  feeds.json\n{profile.digest}  wiki.json\n"


def test_check_prints_how_many_paths_a_field_profile_keeps_and_redacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(tmp_path)
    fields = {"keep": ["item_id", "title", "contact.email"], "redact": {"contact.email": "mask"}}
    password = table_fakes.secret(tmp_path / "password", "table-password")
    for name, keys in (("plain.json", {}), ("profiled.json", {"fields": fields})):
        (tmp_path / "profiles" / name).write_text(
            json.dumps(table_fakes.document(password, **keys))
        )
    _run_main(monkeypatch, tmp_path, settings, "--check")

    def digest(**keys: Any) -> str:
        return parse_profile(json.dumps(table_fakes.document(password, **keys)).encode()).digest

    assert capsys.readouterr().out == (
        f"{digest()}  plain.json\n{digest(fields=fields)}  profiled.json  fields keep=3 redact=1\n"
    )


def test_check_reads_the_field_profile_of_a_reader_that_does_not_run_here(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--check` counts a field profile no reader read, or prints a line for
    a profile whose field profile does not load."""
    settings = _settings(tmp_path)
    profile = {"reader": "pages", "origin": "https://docs.example.com"}
    path = tmp_path / "profiles" / "pages.json"
    path.write_text(json.dumps({**profile, "fields": {"keep": ["a", "b"]}}))
    _run_main(monkeypatch, tmp_path, settings, "--check")
    digest = parse_profile(path.read_bytes()).digest
    assert capsys.readouterr().out == f"{digest}  pages.json  fields keep=2 redact=0\n"
    for fields in ({"keep": ["a"], "redact": {"a": "hash"}}, {"keep": "a"}, {"redact": {}}):
        path.write_text(json.dumps({**profile, "fields": fields}))
        with pytest.raises(SystemExit) as stopped:
            _run_main(monkeypatch, tmp_path, settings, "--check")
        assert stopped.value.code == "loom-source-sync: invalid reader profile"
        assert capsys.readouterr().out == ""


def test_a_profile_its_reader_does_not_admit_stops_the_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the process starts, or `--check` prints a digest, with a profile
    that fails its reader's validation, a file that is no profile, or a `profiles_dir`
    that is absent or is no directory."""
    settings = _settings(tmp_path)
    monkeypatch.setitem(service_backend.READERS, "pages", Pages)
    for content in ('{"reader": "pages"}', '{"documents": {}}', "not json"):
        (tmp_path / "profiles" / "wiki.json").write_text(content)
        for arguments in ((), ("--check",)):
            with pytest.raises(SystemExit) as stopped:
                _run_main(monkeypatch, tmp_path, settings, *arguments)
            assert stopped.value.code == "loom-source-sync: invalid reader profile"

    (tmp_path / "a-file").write_text("{}")
    for directory in (tmp_path / "absent", tmp_path / "a-file"):
        unlisted = {**settings, "profiles_dir": str(directory)}
        for arguments in ((), ("--check",)):
            with pytest.raises(SystemExit) as stopped:
                _run_main(monkeypatch, tmp_path, unlisted, *arguments)
            assert stopped.value.code == "loom-source-sync: invalid reader profile"


def test_a_missing_token_file_stops_the_process_and_names_no_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the process starts without a readable token, with a token file
    others can read, or when its refusal names the file."""
    settings = _settings(tmp_path)
    token = Path(settings["loom_token_file"])
    for prepare in (lambda: None, lambda: (token.write_text("token"), token.chmod(0o644))):
        prepare()
        with pytest.raises(SystemExit) as stopped:
            _run_main(monkeypatch, tmp_path, settings)
        assert stopped.value.code == "loom-source-sync: invalid Loom token file"
    monkeypatch.delenv(sync_main.CONFIG_VARIABLE)
    with pytest.raises(SystemExit) as stopped:
        sync_main.main()
    assert (
        stopped.value.code
        == f"loom-source-sync: {sync_main.CONFIG_VARIABLE} names no settings file"
    )


class _Waits:
    """The loop's waits, in order; the stop is set when `stop_after` of them were asked."""

    def __init__(self, stop_after: int) -> None:
        self.asked: list[float] = []
        self._stop_after = stop_after

    async def __call__(self, stop: asyncio.Event, seconds: float) -> None:
        self.asked.append(seconds)
        if len(self.asked) >= self._stop_after:
            stop.set()


async def _serve(loom: LoomOps, backend: ServiceBackend, waits: _Waits, **options: Any) -> None:
    await serve(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(),
        poll_seconds=60,
        stop=asyncio.Event(),
        wait=waits,
        **{"jitter": lambda: 0.0, **options},
    )


def _backend() -> ServiceBackend:
    return ServiceBackend([parse_profile(json.dumps(_PAGES).encode())], {"pages": Pages})


async def test_the_loop_sleeps_what_the_claim_answered() -> None:
    """Fails when a turn that ended is not followed by the next claim at once, when the
    wait after `none` is not the claim's hint capped by `poll_seconds`, or when the
    jitter shortens a wait or adds more than a tenth."""
    backend = _backend()
    loom = Loom(digest=backend.digests[0], due=2)
    waits = _Waits(stop_after=2)

    await _serve(loom, backend, waits)

    # Two turns back to back, then a wait of the hint, then a claim and a second wait.
    assert [name for name, _ in loom.ops if name in ("claim", "commit")] == [
        "claim",
        "commit",
        "commit",
        "claim",
        "commit",
        "commit",
        "claim",
        "claim",
    ]
    assert waits.asked == [45.0, 45.0]

    loom.retry_after_s = 900
    capped = _Waits(stop_after=1)
    await _serve(loom, backend, capped, jitter=lambda: 1.0)
    assert capped.asked == [pytest.approx(66.0)]


@pytest.mark.parametrize(
    ("paced", "waited"),
    [
        # A wait too long to sit out, and the model gateway's pacing of a put.
        ([refusal(429, "RATE_LIMITED", retry_after_s=3_600)], 60.0),
        ([refusal(503, "MODEL_CALL_DEFERRED", retry_after_s=120)], 60.0),
        # A wait that was sat out once and asked again.
        ([refusal(429, "RATE_LIMITED", retry_after_s=20)] * 2, 20.0),
        # A limiter that names no wait.
        ([httpx.Response(429, text="slow down")], 60.0),
    ],
)
async def test_a_turn_the_server_paced_is_followed_by_a_wait(
    paced: list[httpx.Response], waited: float
) -> None:
    """Fails when a turn that a rate limit ended is followed by a claim at once, or by
    a wait that is not what the answer asked, `poll_seconds` at most."""
    backend = _backend()
    served = Loom(digest=backend.digests[0], due=2)
    answers = list(paced)

    def pace(op: str, request: httpx.Request) -> httpx.Response | None:
        return answers.pop(0) if op == "put" and answers else None

    async def sat_out(seconds: float) -> None:
        pass

    loom = HttpLoom(
        origin="https://loom.example",
        org="acme",
        token=lambda: "token",
        transport=over_http(served, pace),
        sleep=sat_out,
    )
    waits = _Waits(stop_after=1)

    await _serve(loom, backend, waits)
    await loom.aclose()

    # The paced turn ends with its last commit, and no second claim precedes the wait.
    assert [name for name, _ in served.ops] == ["claim", "stored", "commit"]
    assert (served.sent("commit")[0]["done"], served.sent("commit")[0]["error"]) == (True, "")
    assert waits.asked == [waited]


@pytest.mark.parametrize(
    ("op", "failure"),
    [
        ("claim", LoomError("UNAVAILABLE")),
        ("commit", LoomError("UNAVAILABLE")),
        ("commit", ClaimLost("CLAIM_LOST")),
    ],
)
async def test_a_turn_that_did_not_end_is_followed_by_a_wait(op: str, failure: LoomError) -> None:
    """Fails when a claim that failed, a turn whose commits failed or a turn whose claim
    was lost is followed by another claim before `poll_seconds` passed."""
    backend = _backend()
    loom = Loom(digest=backend.digests[0], due=2)
    loom.fails[op] = failure
    waits = _Waits(stop_after=1)

    await _serve(loom, backend, waits)

    assert waits.asked == [60.0] and len(loom.sent("claim")) == 1


async def test_a_server_without_the_ops_is_retried_at_poll_seconds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a server that does not serve the turn ops stops the process, is
    asked again before `poll_seconds`, or is logged about at every poll."""
    caplog.set_level("INFO")
    backend = _backend()
    loom = Loom(digest=backend.digests[0])
    loom.fails["claim"] = OpsUnavailable("UNKNOWN_OP")
    waits = _Waits(stop_after=3)

    await _serve(loom, backend, waits)

    assert waits.asked == [60.0, 60.0, 60.0] and len(loom.sent("claim")) == 3
    assert len([record for record in caplog.records if "does not serve" in record.message]) == 1


async def test_without_a_profile_nothing_is_claimed() -> None:
    """Fails when a worker that holds no profile sends a claim, which names at least
    one digest, or stops instead of idling."""
    loom, waits = Loom(), _Waits(stop_after=2)
    await _serve(loom, ServiceBackend([]), waits)
    assert loom.ops == [] and waits.asked == [60.0, 60.0]


async def test_sigterm_ends_after_the_current_op(caplog: pytest.LogCaptureFixture) -> None:
    """Fails when SIGTERM cuts the op in flight, when any op is sent after it, or when
    the loop goes on to another claim."""
    caplog.set_level("INFO")
    backend = _backend()
    loom = Loom(digest=backend.digests[0], due=5)
    loom.release = asyncio.Event()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    stop_on_signals(loop, stop)
    try:
        serving = asyncio.create_task(
            serve(
                loom,
                backend,
                readers=backend.readers,
                digests=backend.digests,
                limits=SyncLimits(),
                poll_seconds=60,
                stop=stop,
            )
        )
        await loom.put_arrived.wait()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.05)
        # The put in flight is not cut: the loop waits for its answer.
        assert stop.is_set() and not serving.done()
        loom.release.set()
        await asyncio.wait_for(serving, 5)
    finally:
        for number in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(number)

    assert [name for name, _ in loom.ops] == ["claim", "stored", "put"]
    # The turn did not end: the next claim resumes it from the server's checkpoint.
    assert not [record for record in caplog.records if "source turn" in record.message]


def _settings_with_token(tmp_path: Path) -> sync_main._Settings:
    """The settings of a worker whose token file holds a token."""
    settings = parse_settings(json.dumps(_settings(tmp_path)).encode())
    token = Path(settings.loom_token_file)
    token.write_text("token")
    token.chmod(0o400)
    return settings


async def test_sigterm_ends_the_wait_a_rate_limit_asked(tmp_path: Path) -> None:
    """Fails when SIGTERM leaves the worker waiting out a rate limit, or the op that
    was refused is sent again after it."""
    backend = _backend()
    served = Loom(digest=backend.digests[0], due=5)
    limited = asyncio.Event()
    puts: list[httpx.Request] = []

    def limit(op: str, request: httpx.Request) -> httpx.Response | None:
        if op != "put":
            return None
        puts.append(request)
        limited.set()
        return refusal(429, "RATE_LIMITED", retry_after_s=30)

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    stop_on_signals(loop, stop)
    # The client as the process builds it: its wait for a rate limit hears the stop.
    loom = sync_main._loom(_settings_with_token(tmp_path), stop, transport=over_http(served, limit))
    try:
        serving = asyncio.create_task(
            serve(
                loom,
                backend,
                readers=backend.readers,
                digests=backend.digests,
                limits=SyncLimits(),
                poll_seconds=60,
                stop=stop,
            )
        )
        await limited.wait()
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(serving, 2)
    finally:
        for number in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(number)
        await loom.aclose()

    # The refused put was not sent a second time, and no commit followed the stop.
    assert len(puts) == 1 and [name for name, _ in served.ops] == ["claim", "stored"]


async def test_a_turn_logs_one_line_with_its_source_and_no_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a turn logs no line, more than one, or a line without its source,
    counts and outcome, or with a claim, a title or a document's text."""
    caplog.set_level("DEBUG")
    backend = _backend()
    await _serve(Loom(digest=backend.digests[0]), backend, _Waits(stop_after=1))

    (line,) = [record.getMessage() for record in caplog.records if record.name.startswith("loom_")]
    assert "source='team/wiki' outcome=done listing=complete error= " in line
    assert "'listed': 2, 'uploaded': 2" in line
    for secret in ("w1.1.claim", "Title of", "text a"):
        assert secret not in line


def test_the_sync_worker_loads_no_listener() -> None:
    """Fails when the sync entry point imports the read service, its HTTP server or the
    credential store: the sync worker listens to nothing and holds no sealed credential."""
    script = (
        "import sys, loom_source_worker.sync_main\n"
        "loaded = [name for name in ('uvicorn', 'starlette', 'loom_source_worker.main',"
        " 'loom_source_worker.http_service', 'loom_source_worker.credential_store',"
        " 'loom_source_worker.read_service') if name in sys.modules]\n"
        "print('loaded:', ','.join(loaded))"
    )
    ran = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, "loaded: \n", "")


@pytest.mark.parametrize(
    ("command", "names"),
    [("qualify", ("--offline", "--live", "--fixtures-digest")), ("spec-check", ("--profile",))],
)
def test_a_subcommand_reads_no_settings_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    names: tuple[str, ...],
) -> None:
    """Fails when `qualify` or `spec-check` reads the settings file, which an operator
    checking a spec on a laptop has none of, or its help names none of its options."""
    monkeypatch.setenv(sync_main.CONFIG_VARIABLE, str(tmp_path / "absent.json"))
    monkeypatch.setattr(sys, "argv", ["loom-source-sync", command, "--help"])
    with pytest.raises(SystemExit) as exited:
        sync_main.main()
    assert exited.value.code == 0
    out = capsys.readouterr().out
    assert all(name in out for name in names)


def test_an_unknown_subcommand_exits_2_with_a_usage_naming_each_subcommand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an unknown subcommand serves, reads the settings file or exits
    without the usage line that names `qualify` and `spec-check`."""
    monkeypatch.setenv(sync_main.CONFIG_VARIABLE, str(tmp_path / "absent.json"))
    monkeypatch.setattr(sys, "argv", ["loom-source-sync", "qualfy"])
    with pytest.raises(SystemExit) as exited:
        sync_main.main()
    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("usage: loom-source-sync")
    assert "qualify" in err and "spec-check" in err
