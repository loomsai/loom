"""`loom lite`'s supervisor (`server.cli.lite`) with fake children and fake health:
what it starts, how it tells the Loom serving its directory from any other, when it
calls a server up, and how it stops."""

from __future__ import annotations

import argparse
import itertools
import json
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.cli import lite
from server.settings import Settings

_PIDS = itertools.count(5000)


class _Proc:
    """A child that runs for `polls` polls, then exits 0; terminate ends it at once
    unless it ignores SIGTERM, when only kill does."""

    def __init__(
        self, argv: list[str], env: dict[str, str], polls: int, *, ignores_term: bool = False
    ) -> None:
        self.argv, self.env, self.polls = argv, env, polls
        self.pid = next(_PIDS)
        self.returncode: int | None = None
        self.terminated = self.killed = False
        self.ignores_term = ignores_term

    def poll(self) -> int | None:
        if self.polls > 0:
            self.polls -= 1
            return None
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self.ignores_term:
            self.polls = 0

    def wait(self, timeout: float | None = None) -> int | None:
        if self.polls > 0 and timeout is not None:
            raise subprocess.TimeoutExpired(self.argv, timeout)
        return self.poll()

    def kill(self) -> None:
        self.killed, self.polls = True, 0


def _lite(
    monkeypatch: pytest.MonkeyPatch,
    data: Path,
    *,
    health: list[dict[str, Any] | None],
    ready: list[tuple[bool, list[str]]] | None = None,
    server_polls: int = 5,
    env: dict[str, str] | None = None,
    proc: type[_Proc] = _Proc,
) -> tuple[list[_Proc], list[str], int]:
    """Run `loom lite` on `data` with fake children and a fake answer per health and
    readiness call (the last one repeats). An `instance` of "server" in a health body
    is the started server's. The started children, what the running file said while
    the banner printed, and the exit code."""
    started: list[_Proc] = []
    shown: list[str] = []
    ready = ready or [(True, [])]

    def popen(argv: list[str], **kwargs: Any) -> _Proc:
        server = "server.cli" in argv
        started.append(proc(argv, kwargs["env"], server_polls if server else 1000))
        return started[-1]

    def running(url: str) -> dict[str, Any] | None:
        body = health.pop(0) if len(health) > 1 else health[0]
        if body is not None and body.get("instance") == "server":
            server = next(p for p in started if "server.cli" in p.argv)
            body = {**body, "instance": f"host:{server.pid}"}
        return body

    def readiness(url: str) -> tuple[bool, list[str]]:
        return ready.pop(0) if len(ready) > 1 else ready[0]

    monkeypatch.setattr(lite.subprocess, "Popen", popen)
    monkeypatch.setattr(lite, "_running", running)
    monkeypatch.setattr(lite, "_readiness", readiness)
    monkeypatch.setattr(lite, "_fetch_model", lambda settings, env: True)
    monkeypatch.setattr(lite.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        lite, "print_connect", lambda **kw: shown.append((data / "lite.json").read_text())
    )
    for name in ("LOOM_INSTANCE_LABEL", "LOOM_JWT_SECRET", "LOOM_DOCUMENT_EXTRACTOR_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_EMBEDDING_MODEL", "fake-ngram-1024")
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    code = lite.run(argparse.Namespace(port=7781, path=str(data), open=False))
    return started, shown, code


_UP = {"status": "ok", "instance": "server", "build_commit": "abc"}


def test_lite_starts_the_server_and_its_extractor_on_loopback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-not-for-the-extractor")
    monkeypatch.setenv("LOOM_EXTRACTOR_MEMORY_MB", "512")
    data = tmp_path / "lite"
    (extractor, server), shown, code = _lite(monkeypatch, data, health=[None, None, _UP])
    assert code == 0
    assert server.argv[-5:] == ["serve", "--host", "127.0.0.1", "--port", "7781"]
    assert server.env["LOOM_STORAGE"] == "chdb" and server.env["LOOM_CHDB_PATH"] == str(data)
    assert server.env["LOOM_INSTANCE_LABEL"] == "lite:7781"
    assert server.env["LOOM_EMBEDDING_MODEL"] == "fake-ngram-1024"  # the environment wins
    # The directory's own secret, owner-only, made once.
    key = data / "loom.key"
    assert server.env["LOOM_JWT_SECRET"] == key.read_text() and len(key.read_text()) == 64
    assert (key.stat().st_mode & 0o777, data.stat().st_mode & 0o777) == (0o600, 0o700)
    # The extractor on loopback with this start's token, and nothing else of this
    # environment: a parser it runs can read it. Its children may not read the data.
    assert extractor.argv[-2:] == ["-m", "loom_extractor"]
    url, token = extractor.env["LOOM_EXTRACTOR_HOST"], extractor.env["LOOM_EXTRACTOR_TOKEN"]
    assert server.env["LOOM_DOCUMENT_EXTRACTOR_URL"] == (
        f"http://{url}:{extractor.env['LOOM_EXTRACTOR_PORT']}"
    )
    assert url == "127.0.0.1" and server.env["LOOM_DOCUMENT_EXTRACTOR_TOKEN"] == token
    assert set(extractor.env) == {
        "PATH",
        "LOOM_EXTRACTOR_HOST",
        "LOOM_EXTRACTOR_PORT",
        "LOOM_EXTRACTOR_TOKEN",
        "LOOM_EXTRACTOR_MEMORY_MB",
        "LOOM_EXTRACTOR_PRIVATE_DIR",
    }
    assert extractor.env["LOOM_EXTRACTOR_PRIVATE_DIR"] == str(data)
    # Named while it runs, for a second start or the SDK; stopped with it.
    assert [json.loads(s) for s in shown] == [
        {"pid": os.getpid(), "server_pid": server.pid, "port": 7781, "url": "http://127.0.0.1:7781"}
    ]
    assert not (data / "lite.json").exists() and extractor.terminated


def test_lite_keeps_the_secret_and_extractor_the_settings_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = tmp_path / "lite"
    own = {"LOOM_JWT_SECRET": "s" * 40, "LOOM_DOCUMENT_EXTRACTOR_URL": "http://x.internal:8790"}
    started, _, _ = _lite(monkeypatch, data, health=[None, _UP], env=own)
    (server,) = started
    assert {k: server.env[k] for k in own} == own and not (data / "loom.key").exists()
    assert "LOOM_DOCUMENT_EXTRACTOR_TOKEN" not in server.env


def test_an_existing_directory_is_made_owner_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = tmp_path / "lite"
    data.mkdir(mode=0o755)
    os.chmod(data, 0o755)
    _lite(monkeypatch, data, health=[None, _UP])
    assert data.stat().st_mode & 0o777 == 0o700


def test_lite_reports_the_lite_serving_its_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "lite"
    data.mkdir()
    (data / "lite.json").write_text(
        json.dumps({"pid": 1, "server_pid": 4242, "url": "http://127.0.0.1:7790"})
    )
    started, _, code = _lite(monkeypatch, data, health=[{"status": "ok", "instance": "h:4242"}])
    assert (started, code) == ([], 0) and (data / "lite.json").exists()
    assert f"Loom Lite on {data} is already running at http://127.0.0.1:7790" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize(
    ("running", "answers"),
    [
        # Another process answers at the URL the file names: the file outlived its Lite.
        (
            json.dumps({"pid": 1, "server_pid": 99, "url": "http://127.0.0.1:7790"}),
            [{"status": "ok", "instance": "h:7"}],
        ),
        ("", []),  # empty, or cut short
        ('{"pid": 1, "url"', []),
        ("[1]", []),
    ],
)
def test_a_running_file_that_names_no_live_server_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    running: str,
    answers: list[dict[str, Any] | None],
) -> None:
    data = tmp_path / "lite"
    data.mkdir()
    (data / "lite.json").write_text(running)
    # Then nothing answers on the port until this start's own server.
    started, shown, code = _lite(monkeypatch, data, health=[*answers, None, _UP])
    assert code == 0 and len(started) == 2 and len(shown) == 1


def test_a_port_another_loom_holds_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "lite"
    started, _, code = _lite(monkeypatch, data, health=[{"status": "ok", "instance": "h:7"}])
    assert (started, code) == ([], 1) and not (data / "loom.key").exists()
    assert f"port 7781 is held by another Loom, not Loom Lite on {data}: pass --port" in (
        capsys.readouterr().err
    )


def test_another_servers_answer_does_not_call_this_one_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Another Loom takes the port while this server boots: this server then exits.
    data = tmp_path / "lite"
    (extractor, server), shown, code = _lite(
        monkeypatch, data, health=[None, {"status": "ok", "instance": "h:7"}], server_polls=4
    )
    assert shown == [] and code == 1 and not (data / "lite.json").exists()
    assert extractor.terminated


def test_a_ready_server_is_up_whatever_its_problems_and_a_not_ready_one_is_not(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    degraded = {
        **_UP,
        "status": "degraded",
        "problems": [
            {"severity": "error", "message": "the LLM failed", "fix": "check OPENAI_API_KEY"},
            {"severity": "warn", "message": "a warning", "fix": "nothing"},
        ],
    }
    ready = [(False, ["migrations"]), (False, ["migrations"]), (True, [])]
    _, shown, code = _lite(
        monkeypatch, tmp_path / "lite", health=[None, degraded], ready=ready, server_polls=8
    )
    assert code == 0 and len(shown) == 1
    out = capsys.readouterr().out
    assert "! the LLM failed: check OPENAI_API_KEY" in out and "a warning" not in out


def test_a_server_that_never_serves_gets_no_running_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clock = itertools.count(0.0, 3.0)
    monkeypatch.setattr(lite.time, "monotonic", lambda: next(clock))
    data = tmp_path / "lite"
    _, shown, code = _lite(
        monkeypatch, data, health=[None, _UP], ready=[(False, ["keyring"])], server_polls=12
    )
    assert shown == [] and code == 1 and not (data / "lite.json").exists()
    assert "… waiting on keyring" in capsys.readouterr().out


def test_lite_stops_its_extractor_when_the_server_fails_to_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (extractor, server), shown, _ = _lite(
        monkeypatch, tmp_path / "lite", health=[None], server_polls=2
    )
    assert shown == [] and extractor.terminated and not server.terminated


class _Stubborn(_Proc):
    """A server that ignores SIGTERM: a Ctrl-C comes once it serves, and a second
    signal while the supervisor waits on it (a second Ctrl-C, or a service manager's
    repeat)."""

    def __init__(self, argv: list[str], env: dict[str, str], polls: int) -> None:
        super().__init__(argv, env, polls, ignores_term="server.cli" in argv)
        self.calls = 0

    def poll(self) -> int | None:
        self.calls += 1
        if self.ignores_term and self.calls == 20:
            raise KeyboardInterrupt
        return super().poll()

    def wait(self, timeout: float | None = None) -> int | None:
        if self.ignores_term and self.terminated and not self.killed:
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)
        return super().wait(timeout)


def test_a_second_signal_while_stopping_kills_both_children_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = tmp_path / "lite"
    before = signal.getsignal(signal.SIGTERM)
    (extractor, server), shown, code = _lite(
        monkeypatch, data, health=[None, _UP], server_polls=10**6, proc=_Stubborn
    )
    # The server ran until stopped: the banner came, then the supervisor was told to stop.
    assert len(shown) == 1
    assert server.killed and extractor.terminated and extractor.returncode is not None
    assert not (data / "lite.json").exists()
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_start_while_another_holds_the_directory_waits_for_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "lite"
    data.mkdir()
    other = lite._lock(data)
    assert other is not None and lite._lock(data) is None
    named = iter([False, False, False, True])

    def already_running(d: Path) -> str | None:
        return "http://127.0.0.1:7790" if next(named, True) else None

    monkeypatch.setattr(lite, "_already_running", already_running)
    try:
        started, _, code = _lite(monkeypatch, data, health=[None])
    finally:
        os.close(other)
    assert (started, code) == ([], 0)
    out = capsys.readouterr().out
    assert "starting on" in out and "already running at http://127.0.0.1:7790" in out


def test_a_start_after_another_ended_without_serving_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = tmp_path / "lite"
    data.mkdir()
    other = lite._lock(data)
    assert other is not None
    real_lock = lite._lock
    tries = iter([None])

    def lock(d: Path) -> int | None:
        if next(tries, 0) is None:
            return None  # the first try finds it held
        os.close(other)  # then the other start ends
        return real_lock(d)

    monkeypatch.setattr(lite, "_lock", lock)
    started, shown, code = _lite(monkeypatch, data, health=[None, _UP])
    assert code == 0 and len(started) == 2 and len(shown) == 1


def test_the_secret_is_made_once_and_a_damaged_one_refused(tmp_path: Path) -> None:
    key = lite.secret(tmp_path)
    assert len(key) == 64 and lite.secret(tmp_path) == key
    assert (tmp_path / "loom.key").stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["loom.key"]  # no temp file left
    (tmp_path / "loom.key").write_text("")
    with pytest.raises(SystemExit, match="loom.key is empty or damaged: restore it"):
        lite.secret(tmp_path)


def test_a_secret_another_start_made_first_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_link = os.link

    def link(src: str, dst: str) -> None:
        Path(dst).write_text("k" * 64)  # the other start linked its key first
        real_link(src, dst)

    monkeypatch.setattr(lite.os, "link", link)
    assert lite.secret(tmp_path) == "k" * 64


def test_the_extractor_starts_again_later_after_each_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = [100.0]
    starts: list[_Proc] = []
    monkeypatch.setattr(lite.time, "monotonic", lambda: now[0])

    def popen(argv: list[str], **kwargs: Any) -> _Proc:
        starts.append(_Proc(argv, kwargs["env"], 0))  # exits at its first poll
        return starts[-1]

    monkeypatch.setattr(lite.subprocess, "Popen", popen)
    extractor = lite._Extractor(tmp_path / "extractor.log")
    extractor.start()
    for restarts, wait in enumerate((2.0, 4.0), start=1):
        extractor.keep_up()  # it exited: the next start waits `wait` seconds
        now[0] += wait - 0.5
        extractor.keep_up()
        assert len(starts) == restarts
        now[0] += 0.5
        extractor.keep_up()
        assert len(starts) == restarts + 1


def test_an_extractor_that_refused_to_start_is_said_once_and_not_restarted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from loom_extractor import __main__ as entry

    assert lite._EXTRACTOR_REFUSED == entry.EXIT_REFUSED_TO_START
    now = [100.0]
    starts: list[_Proc] = []
    monkeypatch.setattr(lite.time, "monotonic", lambda: now[0])

    def popen(argv: list[str], **kwargs: Any) -> _Proc:
        starts.append(_Proc(argv, kwargs["env"], 0))
        starts[-1].returncode = lite._EXTRACTOR_REFUSED  # a kernel without Landlock, say
        return starts[-1]

    monkeypatch.setattr(lite.subprocess, "Popen", popen)
    extractor = lite._Extractor(tmp_path / "extractor.log")
    extractor.start()
    for _ in range(5):
        extractor.keep_up()
        now[0] += lite._RESTART_MAX_S
    assert len(starts) == 1
    out = capsys.readouterr().out
    assert out.count("! the extractor cannot run here") == 1
    assert "documents are stored but not extracted" in out


class _SignalledAtFirstPoll(_Proc):
    """A child the supervisor stops while a second Ctrl-C comes: the signal arrives as
    `_stop` first looks at it."""

    def __init__(self) -> None:
        super().__init__(["server.cli"], {}, 10**6, ignores_term=True)
        self.signalled = False

    def poll(self) -> int | None:
        if not self.signalled:
            self.signalled = True
            handler = signal.getsignal(signal.SIGINT)
            assert callable(handler)
            handler(signal.SIGINT, None)
        return super().poll()


def test_a_signal_as_the_stop_begins_kills_the_child_and_does_not_interrupt_it() -> None:
    signums = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = {s: signal.getsignal(s) for s in signums}
    signal.signal(signal.SIGINT, signal.default_int_handler)
    child = _SignalledAtFirstPoll()
    try:
        lite._stop([child, None])  # type: ignore[list-item]
    except KeyboardInterrupt:
        pytest.fail("the signal interrupted the stop, which left its child running")
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)
    assert child.killed


def test_the_running_file_is_removed_when_the_stop_is_interrupted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def interrupted(procs: list[Any]) -> None:
        for p in procs:
            if p is not None:
                p.kill()
        raise KeyboardInterrupt

    monkeypatch.setattr(lite, "_stop", interrupted)
    data = tmp_path / "lite"
    _, shown, code = _lite(monkeypatch, data, health=[None, _UP])
    assert len(shown) == 1 and code == 0 and not (data / "lite.json").exists()


def test_a_ctrl_c_while_another_start_holds_the_directory_exits_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = tmp_path / "lite"
    data.mkdir()
    other = lite._lock(data)
    assert other is not None
    waits = iter([None])

    def already_running(d: Path) -> str | None:
        if next(waits, "ctrl-c") == "ctrl-c":
            raise KeyboardInterrupt
        return None

    monkeypatch.setattr(lite, "_already_running", already_running)
    try:
        started, _, code = _lite(monkeypatch, data, health=[None])
    except KeyboardInterrupt:
        pytest.fail("the Ctrl-C left `loom lite` as a traceback")
    finally:
        os.close(other)
    assert (started, code) == ([], 130)


def test_a_ctrl_c_during_the_model_fetch_exits_cleanly_and_frees_the_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = tmp_path / "lite"
    real_settings = lite._settings

    def fetch(settings: Any, env: dict[str, str]) -> bool:
        raise KeyboardInterrupt

    def settings_then_fetch(args: argparse.Namespace) -> Any:
        monkeypatch.setattr(lite, "_fetch_model", fetch)  # after _lite stubs it
        return real_settings(args)

    monkeypatch.setattr(lite, "_settings", settings_then_fetch)
    try:
        started, _, code = _lite(monkeypatch, data, health=[None])
    except KeyboardInterrupt:
        pytest.fail("the Ctrl-C left `loom lite` as a traceback")
    assert (started, code) == ([], 130)
    lock = lite._lock(data)
    assert lock is not None
    os.close(lock)


def test_the_local_model_is_fetched_before_the_server_only_when_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.embedding.local_models import PINNED

    fetched: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> Any:
        fetched.append(argv)
        return type("Done", (), {"returncode": 0})()

    monkeypatch.setattr(lite.subprocess, "run", run)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        storage="chdb",
        embedding_model="local",
        local_embedding_model_dir=str(tmp_path),
    )
    assert lite._fetch_model(settings, {})
    assert fetched[0][-2:] == ["fetch", "bge-small"]
    where = tmp_path / "bge-small" / PINNED["bge-small"].revision
    where.mkdir(parents=True)
    for name in PINNED["bge-small"].files:
        (where / name).touch()
    assert lite._fetch_model(settings, {}) and len(fetched) == 1
    hosted = Settings(_env_file=None, storage="chdb", embedding_model="fake-ngram-1024")  # type: ignore[call-arg]
    assert lite._fetch_model(hosted, {}) and len(fetched) == 1


def test_lite_says_whether_ask_ai_has_its_local_model(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import urllib.request

    listed: dict[str, Any] | None = {"data": [{"id": "qwen3:8b"}]}

    def urlopen(url: str, timeout: float) -> Any:
        assert url == "http://localhost:11434/v1/models"
        if listed is None:
            raise ConnectionRefusedError
        return io.BytesIO(json.dumps(listed).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    base = "http://localhost:11434/v1/"
    assert "answers with qwen3:8b" in lite._ask_ai(base, "qwen3:8b")
    listed = {"data": []}
    assert "does not serve: ollama pull qwen3:8b" in lite._ask_ai(base, "qwen3:8b")
    listed = None
    assert "install Ollama" in lite._ask_ai(base, "qwen3:8b")


def test_the_extractor_takes_its_own_settings_from_lite_s_settings_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`LOOM_EXTRACTOR_*` lines in `<data>/loom.env` reach the extractor, under the
    shell's; nothing else of the file does."""
    data = tmp_path / "lite"
    data.mkdir()
    (data / lite.SETTINGS_FILE).write_text(
        "LOOM_EXTRACTOR_OCR_LANGUAGES=deu\nLOOM_EXTRACTOR_MEMORY_MB=256\nOPENAI_API_KEY=sk-file\n"
    )
    monkeypatch.delenv("LOOM_ENV_FILE", raising=False)
    monkeypatch.delenv("LOOM_EXTRACTOR_OCR_LANGUAGES", raising=False)
    monkeypatch.setenv("LOOM_EXTRACTOR_MEMORY_MB", "512")
    (extractor, _server), _, code = _lite(monkeypatch, data, health=[None, _UP])
    assert code == 0
    assert extractor.env["LOOM_EXTRACTOR_OCR_LANGUAGES"] == "deu"
    assert extractor.env["LOOM_EXTRACTOR_MEMORY_MB"] == "512"
    assert "OPENAI_API_KEY" not in extractor.env


def test_lite_reads_its_data_directorys_settings_not_the_start_directorys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Wherever it starts, Lite reads `<data>/loom.env`, and its server is told the same
    file; LOOM_ENV_FILE names another, and empty reads none."""
    start, data = tmp_path / "project", tmp_path / "lite"
    start.mkdir()
    data.mkdir()
    (start / ".env").write_text("LOOM_ASSISTANT_MODEL=from-the-project\n")
    (data / lite.SETTINGS_FILE).write_text("LOOM_ASSISTANT_MODEL=qwen3:4b\n")
    monkeypatch.chdir(start)
    for name in ("LOOM_ENV_FILE", "LOOM_ASSISTANT_MODEL", "LOOM_CHDB_PATH"):
        monkeypatch.delenv(name, raising=False)
    args = argparse.Namespace(port=7781, path=str(data), open=False)
    assert lite._settings(args).assistant_model == "qwen3:4b"
    started, _, _ = _lite(monkeypatch, data, health=[None, _UP])
    assert started[-1].env["LOOM_ENV_FILE"] == str(data / lite.SETTINGS_FILE)
    monkeypatch.setenv("LOOM_CHDB_PATH", str(data))  # no --path: the same directory
    assert lite._settings(argparse.Namespace(path=None)).assistant_model == "qwen3:4b"
    monkeypatch.setenv("LOOM_ENV_FILE", str(start / ".env"))
    assert lite._settings(args).assistant_model == "from-the-project"
    monkeypatch.setenv("LOOM_ENV_FILE", "")
    assert lite._settings(args).assistant_model == "qwen3:8b"  # Lite's own default


def test_the_lite_command_puts_no_start_directory_env_file_in_its_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.cli import app

    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-from-the-project\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LOOM_ENV_FILE", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    seen: list[str | None] = []
    monkeypatch.setattr(
        lite, "run", lambda args: seen.append(os.environ.get("ANTHROPIC_API_KEY")) or 0
    )
    assert app.main(["lite", "--path", str(tmp_path / "lite")]) == 0
    assert seen == [None]


def test_the_banner_names_ask_ais_model_as_the_server_holds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model changed in the dashboard outlives a restart in the server, not in the
    settings this start read."""
    import io
    import urllib.request

    rows: Any = {
        "assistant_": [{"name": "assistant_model", "value": "qwen3:4b", "live": True}],
        "local_llm_": [{"name": "local_llm_base_url", "value": "http://h:1/v1", "live": True}],
    }

    def urlopen(request: Any, timeout: float) -> Any:
        if rows is None:
            raise ConnectionRefusedError
        prefix = json.loads(request.data)["prefix"]
        return io.BytesIO(json.dumps({"settings": rows[prefix]}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    start = Settings(storage="chdb", assistant_model="qwen3:8b")
    held = lite._held_assistant(start, "http://127.0.0.1:7781")
    assert (held.assistant_model, held.local_llm_base_url) == ("qwen3:4b", "http://h:1/v1")
    rows = None
    assert lite._held_assistant(start, "http://127.0.0.1:7781") is start


def _restored(tmp_path: Path) -> Path:
    """A data directory as a Lite start leaves it, with the engine's metadata/."""
    data = tmp_path / "lite"
    (data / "metadata").mkdir(parents=True)
    return data


def _restore_cleanup(
    monkeypatch: pytest.MonkeyPatch, data: Path, *, apply: bool = False, codes: tuple[int, ...] = ()
) -> tuple[list[tuple[list[str], dict[str, str]]], int]:
    """Run `loom lite --restore-cleanup` on `data` with each child it runs recorded and
    exiting with the next of `codes` (0 past them); the children and the exit code."""
    ran: list[tuple[list[str], dict[str, str]]] = []
    exits = iter(codes)

    def run(argv: list[str], *, env: dict[str, str], check: bool) -> Any:
        ran.append((argv, env))
        return subprocess.CompletedProcess(argv, next(exits, 0))

    def no_start(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the restore cleanup starts no server, extractor or model fetch")

    monkeypatch.setattr(lite.subprocess, "run", run)
    monkeypatch.setattr(lite.subprocess, "Popen", no_start)
    monkeypatch.setattr(lite, "_fetch_model", no_start)
    for name in ("LOOM_JWT_SECRET", "LOOM_ENV_FILE", "LOOM_CHDB_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_EMBEDDING_MODEL", "fake-ngram-1024")
    args = argparse.Namespace(
        port=7781, path=str(data), open=False, restore_cleanup=True, apply=apply
    )
    return ran, lite.restore_cleanup(args)


@pytest.mark.parametrize("apply", [False, True])
def test_the_restore_cleanup_migrates_then_cleans_under_lites_settings_and_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, apply: bool
) -> None:
    data = _restored(tmp_path)
    key = lite.secret(data)
    ran, code = _restore_cleanup(monkeypatch, data, apply=apply)
    assert code == 0
    assert [argv[-2:] if argv[-1].startswith("--") else argv[-1:] for argv, _ in ran] == [
        ["migrate"],
        ["restore-cleanup", "--apply" if apply else "--dry-run"],
    ]
    for argv, env in ran:
        assert argv[:3] == [lite.sys.executable, "-m", "server.cli"]
        assert env["LOOM_STORAGE"] == "chdb" and env["LOOM_CHDB_PATH"] == str(data)
        assert env["LOOM_ENV_FILE"] == str(data / lite.SETTINGS_FILE)
        assert env["LOOM_JWT_SECRET"] == key


def test_the_restore_cleanup_stops_at_the_first_failing_step(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = _restored(tmp_path)
    lite.secret(data)
    ran, code = _restore_cleanup(monkeypatch, data, apply=True, codes=(1,))
    assert code == 1 and [argv[-1] for argv, _ in ran] == ["migrate"]
    ran, code = _restore_cleanup(monkeypatch, data, apply=True, codes=(0, 2))
    assert code == 2 and len(ran) == 2


def test_the_restore_cleanup_refuses_a_held_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _restored(tmp_path)
    lite.secret(data)
    other = lite._lock(data)
    try:
        ran, code = _restore_cleanup(monkeypatch, data)
    finally:
        os.close(other)
    assert (ran, code) == ([], 1)
    assert f"another loom lite holds {data}" in capsys.readouterr().err
    # A server its killed supervisor left serving holds it too.
    monkeypatch.setattr(lite, "_already_running", lambda d: "http://127.0.0.1:7781")
    ran, code = _restore_cleanup(monkeypatch, data)
    assert (ran, code) == ([], 1)


def test_the_restore_cleanup_refuses_a_directory_without_its_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _restored(tmp_path)
    ran, code = _restore_cleanup(monkeypatch, data)
    assert (ran, code) == ([], 2)
    assert "has no loom.key" in capsys.readouterr().err
    assert not (data / lite.SECRET_FILE).exists()  # no new key that opens nothing


@pytest.mark.parametrize("made", [False, True])
def test_the_restore_cleanup_refuses_a_directory_lite_never_started_on(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    made: bool,
) -> None:
    # A wrong --path, even one holding a key, would get a new empty store.
    data = tmp_path / "lite"
    if made:
        data.mkdir()
        lite.secret(data)
    ran, code = _restore_cleanup(monkeypatch, data)
    assert (ran, code) == ([], 2)
    assert "is not a Loom Lite data directory" in capsys.readouterr().err


def test_apply_without_the_restore_cleanup_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from server.cli import app

    monkeypatch.setattr(lite, "run", lambda args: 0)
    assert app.main(["lite", "--path", str(tmp_path / "lite"), "--apply"]) == 2
