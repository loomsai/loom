"""`loom lite`: Loom Lite, the server on embedded chDB for one user on this machine
(docs/architecture/loom-lite.md).

This process supervises two children, each in a process group of its own so that
it alone signals them: the server (`loom serve` on loopback with
`LOOM_STORAGE=chdb`) and, unless the settings name an extractor, the reference
extractor (`python -m loom_extractor`) on a free loopback port with a token made for
this start, restarted if it exits. It holds `LOCK_FILE` for its life, so one start at
a time runs on a data directory. Before the server starts, the data directory gets
its secret (`SECRET_FILE`) and the local embedding model is fetched once. While the
server serves, `RUNNING_FILE` names it, so a second `loom lite` or `loom.lite.start()`
on the same directory finds it.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from server.cli._paths import write_private
from server.cli.up import _http_get_json, print_connect

# Under the data directory: the root secret the server signs with and seals the keys
# saved in the dashboard with (kept with the data it decrypts); the running server's
# {"pid" (this supervisor), "server_pid", "port", "url"}; and the lock a supervisor
# holds while it runs.
SECRET_FILE = "loom.key"
RUNNING_FILE = "lite.json"
LOCK_FILE = "lite.lock"
# The data directory's settings, read in place of a `.env` in the start directory.
SETTINGS_FILE = "loom.env"
_SECRET_MIN_BYTES = 32  # server.auth.keyring.MIN_HMAC_BYTES
_HEALTH_POLL_S = 0.25  # not a setting: a poll interval of this command
_PROGRESS_S = 10.0  # not a setting: how often this command says what it waits for
# The stop bound of Lite's children, above the server's stop at Lite's ready delay of 0.
_STOP_S = 30.0  # not a setting: this command's grace for the processes it started
_RESTART_MAX_S = 60.0  # not a setting: the ceiling of this command's restart pause
_EXTRACTOR_REFUSED = 78  # loom_extractor.__main__.EXIT_REFUSED_TO_START
# How long a start waits for another start on the same directory to serve it.
_OTHER_START_S = 600.0  # not a setting: a wait of one command-line run, not of serving


def _running(url: str) -> dict[str, Any] | None:
    """The health body of a Loom answering at `url`, or None."""
    _, body = _http_get_json(f"{url}/v1/health", timeout=2.0)
    return body if body is not None and "status" in body else None


def _readiness(url: str) -> tuple[bool, list[str]]:
    """Whether the server at `url` serves (`/v1/health/ready` answers 200, the
    criterion a load balancer reads), and the required checks it still fails."""
    status, body = _http_get_json(f"{url}/v1/health/ready", timeout=2.0)
    failing = (body or {}).get("failing")
    return status == 200, [str(f) for f in failing] if isinstance(failing, list) else []


def _is_process(body: dict[str, Any], pid: int) -> bool:
    """Whether a health body came from process `pid` (`instance` is hostname:pid)."""
    return str(body.get("instance", "")).rpartition(":")[2] == str(pid)


def secret(data: Path) -> str:
    """This data directory's root secret, made on its first start. It is published
    whole (written and synced, then linked into place), so a crash leaves no partial
    key, and a key that is there is never replaced: the keys saved in the dashboard
    are sealed with it."""
    path = data / SECRET_FILE
    if not path.exists():
        fd, tmp = tempfile.mkstemp(dir=data, prefix=f".{SECRET_FILE}.")  # 0600
        try:
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32))
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass  # another start made it first: its key is the one
        finally:
            os.unlink(tmp)
    value = path.read_text().strip()
    if len(value.encode()) < _SECRET_MIN_BYTES:
        raise SystemExit(
            f"✗ {path} is empty or damaged: restore it from your backup, as the keys saved "
            "in the dashboard need it; delete it only if this directory holds no data yet"
        )
    return value


def _lock(data: Path) -> int | None:
    """An open descriptor holding this directory's lock, or None while another
    `loom lite` holds it. Not inherited by the children (PEP 446)."""
    fd = os.open(data / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _local_alias(settings: Any) -> str | None:
    """The local model alias the server will embed with, or None for a hosted one."""
    from server.settings.catalog import DEFAULT_LOCAL_EMBEDDING_MODEL

    name = settings.embedding_model
    if name == "local" or name.startswith("local:"):
        return name.partition(":")[2].strip() or DEFAULT_LOCAL_EMBEDDING_MODEL
    return DEFAULT_LOCAL_EMBEDDING_MODEL if settings.embedding_provider == "local" else None


def _fetch_model(settings: Any, env: dict[str, str]) -> bool:
    """Fetch the local model before the server starts, so the first write does not wait
    on it; False when the fetch failed. A model already on disk is not fetched again."""
    from server.embedding.local_models import PINNED

    alias = _local_alias(settings)
    if alias is None or alias not in PINNED:
        return True  # hosted, or an alias the server itself refuses with its own message
    where = Path(settings.local_embedding_model_dir).expanduser() / alias / PINNED[alias].revision
    if all((where / name).exists() for name in PINNED[alias].files):
        return True
    print(f"Fetching the local embedding model {alias} into {where} (once)…", flush=True)
    fetch = [sys.executable, "-m", "server.embedding.local_models", "fetch", alias]
    return subprocess.run(fetch, env=env, stdout=subprocess.DEVNULL, check=False).returncode == 0


class _Extractor:
    """The reference extractor on loopback, from an environment that holds its own
    settings and token alone: a parser it runs can read its environment
    (`loom_extractor.child.sandbox`). Its children may not read the data directory
    (`LOOM_EXTRACTOR_PRIVATE_DIR`)."""

    def __init__(self, log: Path, env_file: str | None = None) -> None:
        self.env_file = env_file
        self.port = _free_port()
        self.token = secrets.token_hex(32)
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = log
        self.proc: subprocess.Popen[bytes] | None = None
        self.restarts = 0
        self.next_start = 0.0
        self.refused = False

    def start(self) -> None:
        from dotenv import dotenv_values

        # Its own settings from Lite's settings file, the shell's over them.
        read = dotenv_values(self.env_file) if self.env_file else {}
        env = {k: v for k, v in read.items() if k.startswith("LOOM_EXTRACTOR_") and v is not None}
        env |= {k: v for k, v in os.environ.items() if k.startswith("LOOM_EXTRACTOR_")}
        env |= {
            "PATH": os.defpath,
            "LOOM_EXTRACTOR_HOST": "127.0.0.1",
            "LOOM_EXTRACTOR_PORT": str(self.port),
            "LOOM_EXTRACTOR_TOKEN": self.token,
            "LOOM_EXTRACTOR_PRIVATE_DIR": str(self.log.parent),
        }
        with self.log.open("ab") as out:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "loom_extractor"],
                env=env,
                cwd="/",
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                start_new_session=True,
            )

    def keep_up(self) -> None:
        """Start it again once it has exited, waiting longer after each exit; one that
        refused to start (its privileges, the kernel, its settings) would refuse again,
        so it is said once and left stopped."""
        if self.proc is None or self.proc.poll() is None or self.refused:
            return
        if self.proc.returncode == _EXTRACTOR_REFUSED:
            self.refused = True
            print(
                f"! the extractor cannot run here, {self.log} says why: documents are stored "
                "but not extracted",
                flush=True,
            )
            return
        now = time.monotonic()
        if not self.next_start:
            self.restarts += 1
            self.next_start = now + min(_RESTART_MAX_S, 2.0**self.restarts)
            print(f"! the extractor exited ({self.proc.returncode}); see {self.log}", flush=True)
        elif now >= self.next_start:
            self.next_start = 0.0
            self.start()


def _stop(procs: list[subprocess.Popen[bytes] | None]) -> None:
    """SIGTERM to each child still running, then SIGKILL to those left after
    `_STOP_S`, one deadline for all. A signal that comes meanwhile (a second Ctrl-C,
    a service manager's repeat) kills them at once rather than interrupting this, so
    no child is left running; its handlers go in before anything else here."""
    children = [p for p in procs if p is not None]

    def escalate(signum: int, frame: object) -> None:
        for p in children:
            if p.poll() is None:
                p.kill()

    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, escalate)
    live = [p for p in children if p.poll() is None]
    if live:
        print("\nStopping Loom Lite…", flush=True)
    for p in live:
        p.terminate()
    deadline = time.monotonic() + _STOP_S
    for p in live:
        try:
            p.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def _interrupted(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def _settings(args: argparse.Namespace) -> Any:
    """Lite's settings, or None once a refused one is reported."""
    from pydantic import ValidationError

    from server.settings import Settings

    data = _data(args)
    try:
        return Settings(_env_file=_env_file(data), storage="chdb", chdb_path=str(data))
    except ValidationError as e:
        print(f"✗ {e.errors()[0]['msg']}", file=sys.stderr)
        return None


def _data(args: argparse.Namespace) -> Path:
    """The data directory: `--path`, else LOOM_CHDB_PATH, else the default. Not read from
    a settings file, which lives in it."""
    from server.settings import Settings

    default = Settings.model_fields["chdb_path"].default
    return Path(args.path or os.environ.get("LOOM_CHDB_PATH") or default).expanduser().resolve()


def _env_file(data: Path) -> str | None:
    """The dotenv file Lite reads: LOOM_ENV_FILE when set (empty reads none), else the
    data directory's own, wherever Lite is started."""
    named = os.environ.get("LOOM_ENV_FILE")
    return (named or None) if named is not None else str(data / SETTINGS_FILE)


def _already_running(data: Path) -> str | None:
    """The URL of the Loom Lite serving `data`: the server `RUNNING_FILE` names,
    when the process answering at its URL is that server."""
    try:
        known = json.loads((data / RUNNING_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(known, dict) or not isinstance(known.get("server_pid"), int):
        return None
    url = str(known.get("url", ""))
    body = _running(url) if url else None
    return url if body is not None and _is_process(body, known["server_pid"]) else None


def _held_by_another_start(data: Path) -> tuple[int | None, str | None]:
    """This directory's lock, or, while another `loom lite` holds it, the URL it
    serves once it does (None when it has not within `_OTHER_START_S`)."""
    if (fd := _lock(data)) is not None:
        return fd, None
    if known := _already_running(data):
        return None, known
    print(f"Loom Lite is starting on {data} in another process; waiting for it…", flush=True)
    deadline = time.monotonic() + _OTHER_START_S
    while time.monotonic() < deadline:
        if known := _already_running(data):
            return None, known
        if (fd := _lock(data)) is not None:  # that start ended without serving
            return fd, None
        time.sleep(_HEALTH_POLL_S)
    return None, None


def _server_env(settings: Any, data: Path, port: int) -> dict[str, str]:
    env = {**os.environ, "LOOM_STORAGE": "chdb", "LOOM_CHDB_PATH": str(data)}
    env.setdefault("LOOM_ENV_FILE", str(data / SETTINGS_FILE))
    env.setdefault("LOOM_INSTANCE_LABEL", f"lite:{port}")
    if settings.jwt_secret_is_dev_default():
        env["LOOM_JWT_SECRET"] = secret(data)
    return env


def restore_cleanup(args: argparse.Namespace) -> int:
    """`loom lite --restore-cleanup`: on a stopped Lite's data directory, apply this
    release's migrations, then `loom restore-cleanup` (with `--apply` when given), each a
    child under the settings and key the server would get. The cleanup runs on the
    schema it was written for, so a dry run migrates the copy too, as its next start
    would. Nothing is served."""
    settings = _settings(args)
    if settings is None:
        return 2
    data = Path(settings.chdb_path).expanduser().resolve()
    # Every Lite start leaves metadata/; a directory without it would get a new, empty
    # store that the cleanup finds nothing in.
    if not (data / "metadata").is_dir():
        print(f"✗ {data} is not a Loom Lite data directory", file=sys.stderr)
        return 2
    lock = _lock(data)
    try:
        if lock is None or _already_running(data):
            print(f"✗ another loom lite holds {data}: stop it first", file=sys.stderr)
            return 1
        if settings.jwt_secret_is_dev_default() and not (data / SECRET_FILE).exists():
            # A new key would open none of the credentials the cleanup revokes.
            print(
                f"✗ {data} has no {SECRET_FILE}: restore it with the directory, or set the "
                "LOOM_JWT_SECRET it was written with",
                file=sys.stderr,
            )
            return 2
        env = _server_env(settings, data, args.port)
        cleanup = ["restore-cleanup", "--apply" if args.apply else "--dry-run"]
        for step in (["migrate"], cleanup):
            done = subprocess.run([sys.executable, "-m", "server.cli", *step], env=env, check=False)
            if done.returncode:
                return done.returncode
        return 0
    finally:
        if lock is not None:
            os.close(lock)


def _bundled_extractor(settings: Any, data: Path, env: dict[str, str]) -> _Extractor | None:
    """The reference extractor, named in the server's `env`, unless the settings
    name an extractor of their own or none is installed."""
    if settings.document_extractor_url or settings.document_extractor_routes():
        return None
    if find_spec("loom_extractor") is None:
        print("! no extractor is installed: documents are stored but not extracted", flush=True)
        return None
    extractor = _Extractor(data / "extractor.log", _env_file(data))
    env["LOOM_DOCUMENT_EXTRACTOR_URL"] = extractor.url
    env["LOOM_DOCUMENT_EXTRACTOR_TOKEN"] = extractor.token
    return extractor


def run(args: argparse.Namespace) -> int:
    settings = _settings(args)
    if settings is None:
        return 2
    url = f"http://127.0.0.1:{args.port}"
    data = Path(settings.chdb_path).expanduser().resolve()
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(data, 0o700)  # an existing directory too: it holds the data and its key
    try:
        lock, known = _held_by_another_start(data)
    except KeyboardInterrupt:  # Ctrl-C while another start held the directory
        return 130
    if lock is None:
        if known:
            print(f"Loom Lite on {data} is already running at {known}")
            return 0
        print(f"✗ another loom lite holds {data} and does not serve it", file=sys.stderr)
        return 1
    previous = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        # Its supervisor is gone, but the server it started may still serve.
        if known := _already_running(data):
            print(f"Loom Lite on {data} is already running at {known}")
            return 0
        if _running(url) is not None:
            print(
                f"✗ port {args.port} is held by another Loom, not Loom Lite on {data}: pass --port",
                file=sys.stderr,
            )
            return 1
        env = _server_env(settings, data, args.port)
        if not _fetch_model(settings, env):
            print(
                "✗ could not fetch the local embedding model; see the error above", file=sys.stderr
            )
            return 1
        extractor = _bundled_extractor(settings, data, env)
        for signum in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, _interrupted)
        try:
            return _supervise(args, settings, data, env, extractor)
        except KeyboardInterrupt:
            return 0
    except KeyboardInterrupt:  # Ctrl-C before a child started (the model fetch, say)
        return 130
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        os.close(lock)


def _wait_until_serving(server: subprocess.Popen[bytes], url: str) -> dict[str, Any] | None:
    """The health body of `server` once it serves at `url`, or None when it exits
    first. Every `_PROGRESS_S` it says which required checks still fail."""
    started = said = time.monotonic()
    failing: list[str] = []
    while server.poll() is None:
        body = _running(url)
        if body is not None and _is_process(body, server.pid):
            ready, failing = _readiness(url)
            if ready:
                return _running(url) or body
        if (now := time.monotonic()) >= said + _PROGRESS_S:
            state = f"waiting on {', '.join(failing)}" if failing else "starting"
            print(f"  … {state} ({now - started:.0f} s)", flush=True)
            said = now
        time.sleep(_HEALTH_POLL_S)
    return None


def _supervise(
    args: argparse.Namespace,
    settings: Any,
    data: Path,
    env: dict[str, str],
    extractor: _Extractor | None,
) -> int:
    """Run the children until the server exits, then stop them; the running file
    names the server while it serves."""
    url = f"http://127.0.0.1:{args.port}"
    running = data / RUNNING_FILE
    # A fresh process: the settings this one loaded name no chDB.
    serve = [sys.executable, "-m", "server.cli", "serve", "--host", "127.0.0.1"]
    server: subprocess.Popen[bytes] | None = None
    wrote = False
    try:
        if extractor is not None:
            extractor.start()
        server = subprocess.Popen(
            [*serve, "--port", str(args.port)], env=env, start_new_session=True
        )
        body = _wait_until_serving(server, url)
        if body is None:
            return server.returncode or 1
        known = {"pid": os.getpid(), "server_pid": server.pid, "port": args.port, "url": url}
        write_private(running, json.dumps(known))
        wrote = True
        _banner(settings, url, body)
        if args.open:
            import webbrowser

            webbrowser.open(f"{url}/")
        while server.poll() is None:
            if extractor is not None:
                extractor.keep_up()
            time.sleep(1.0)
        return server.returncode
    finally:
        try:
            _stop([server, extractor.proc if extractor else None])
        finally:
            if wrote:
                running.unlink(missing_ok=True)


def _banner(settings: Any, url: str, health: dict[str, Any]) -> None:
    build_commit = str(health.get("build_commit") or "unknown")
    if not settings.auth_actually_required():
        print_connect(
            base_url=url,
            mode="single-user",
            org=settings.self_signup_org,
            namespace=settings.default_namespace,
            token="",
            build_commit=build_commit,
        )
    else:
        print(f"\n✓ Loom is up at {url} (build {build_commit}); sign in or sign up at {url}/")
    for problem in health.get("problems") or []:
        if isinstance(problem, dict) and problem.get("severity") == "error":
            print(f"\n! {problem.get('message')}: {problem.get('fix')}")
    # A change in the dashboard outlives a restart in the server, not in this start's view.
    live = settings if settings.auth_actually_required() else _held_assistant(settings, url)
    if live.assistant_enabled and live.assistant_provider == "local":
        print(_ask_ai(live.local_llm_base_url, live.assistant_model))
    named = _env_file(Path(settings.chdb_path))
    print(f"\n  Settings:   {named or 'no settings file'} (read at start)")
    print("\n  Press Ctrl-C to stop.", flush=True)


def _held_assistant(settings: Any, url: str) -> Any:
    """`settings` with Ask AI's live settings as the server at `url` holds them, which this
    process never reads; `settings` as they are when the server does not say."""
    import urllib.request

    held: dict[str, Any] = {}
    for prefix in ("assistant_", "local_llm_"):
        request = urllib.request.Request(
            f"{url}/v1/admin/settings.list",
            data=json.dumps({"prefix": prefix}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                rows = json.loads(response.read()).get("settings", [])
        except (OSError, ValueError, AttributeError):
            return settings
        held |= {
            r["name"]: r["value"]
            for r in rows
            if isinstance(r, dict)
            and r.get("live")
            and r.get("name") in type(settings).model_fields
        }
    return settings.model_copy(update=held)


def _ask_ai(base_url: str, model: str) -> str:
    """Whether the local model server Ask AI calls serves its model, and if not, the fix."""
    import urllib.request

    root = base_url.rstrip("/")
    try:
        with urllib.request.urlopen(f"{root}/models", timeout=2) as r:
            served = {m.get("id") for m in json.load(r).get("data", [])}
    except (OSError, ValueError, AttributeError):
        return (
            f"\n! Ask AI runs {model} on a local model server, and none answers at {root}: "
            f"install Ollama (https://ollama.com), then run: ollama pull {model}"
        )
    if model not in served:
        return f"\n! Ask AI runs {model}, which {root} does not serve: ollama pull {model}"
    return f"\n  Ask AI answers with {model} at {root}"
