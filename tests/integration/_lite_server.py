"""The integration suite against Loom Lite: the server on embedded chDB, and a
ClickHouse HTTP endpoint over the same engine for the tests' own reads.

chDB lets one process open a data directory, so a test process cannot open the
Lite server's store beside it. `serve` runs, in one process, the Lite app
(`server.main:app` under uvicorn with `LOOM_STORAGE=chdb`) and `ChdbHttpShim`, a
ClickHouse-HTTP-compatible endpoint that runs each request on a fresh connection
to that process's engine. The tests then reach the store as they reach a server's,
through `LOOM_CH_HOST`/`LOOM_CH_PORT`, with no fixture or test changed.

The shim does no better than Lite's own transport (`server.core.chdb`): it drops
the settings clickhouse-connect's chDB client drops (`CHDB_TRANSPORT_SETTINGS`:
sessions, query ids, roles' setting, compression flags), so a statement keeps no
session between requests, and it refuses any login but the one it was given, as
Lite refuses a statement sent with another user's login. It listens on 127.0.0.1
only: it is an endpoint with the engine's full rights, behind one password.

`python -m tests.integration._lite_server [pytest args]` starts the reference
extractor and the Lite process on a fresh directory, runs pytest against them with
`LOOM_IT_LITE=1` (tests marked `lite_differs` skip with their reason), and with
`LOOM_IT_LITE_ZERO_SERVER_UUID=1` while the engine reports a zero `serverUUID()`
(tests marked `lite_zero_server_uuid` skip), then stops both and removes the
directory. With `--auth` the server requires a bearer, as the tenant-isolation job's
servers do; the test end-user issuer's two variables pass through from the caller's
environment. Test code only: nothing here ships.
"""

from __future__ import annotations

import argparse
import base64
import email.parser
import email.policy
import gzip
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import warnings
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[2]
_LOOPBACK = "127.0.0.1"
AUTHENTICATION_FAILED = 516
UNKNOWN_SETTING = 115
_MAX_URI = 1 << 20

# What the server process and the tests share, as ci.yml's integration job sets it;
# the ClickHouse target and the storage are added per process.
_SUITE_ENV = {
    "LOOM_AUTH_REQUIRED": "false",
    "LOOM_RUNTIME_OVERRIDES_REFRESH_SECONDS": "1",
    "LOOM_MODEL_CALLS_POLICY_REFRESH_SECONDS": "2",
    "LOOM_BUDGET_SPEND_CACHE_SECONDS": "2",
    "LOOM_EMBEDDING_MODEL": "fake-ngram-1024",
    "LOOM_LLM_PROVIDER": "fake",
    "LOOM_LATENCY_BUDGET_MULTIPLIER": "10",
    "LOOM_MEMORY_WEBHOOK_ALLOW_HTTP": "true",
    "LOOM_MEMORY_WEBHOOK_PRIVATE_HOSTS": _LOOPBACK,
    "LOOM_MEMORY_WEBHOOK_REFRESH_SECONDS": "1",
    "LOOM_BACKGROUND_WORKERS": "off",
    "LOOM_INSTANCE_LABEL": "ci:integration-lite",
    "LOOM_CODE_ORG": "ci",
    "LOOM_CODE_NAMESPACE": "code-ci",
    "LOOM_CODE_REPO": "example/ci",
    "LOOM_CH_DATABASE": "loom",
    # Lite's defaults that the suite's server does not run with: the assistant (off on
    # CI's auth-off server) and open sign-up (off there).
    "LOOM_ASSISTANT_ENABLED": "false",
    "LOOM_SELF_SIGNUP": "off",
    # No checkout .env or settings file: the run names everything it uses.
    "LOOM_ENV_FILE": "",
    "LOOM_SETTINGS_FILE": "",
}
# What `--auth` changes: a server that requires a bearer, with the assistant on its offline
# provider, which calls no model, as the tenant-isolation job's servers run.
_AUTH_ENV = {
    "LOOM_AUTH_REQUIRED": "true",
    "LOOM_INSTANCE_LABEL": "ci:integration-lite-auth",
    "LOOM_ASSISTANT_ENABLED": "true",
    "LOOM_ASSISTANT_PROVIDER": "fake",
}
_CH_USER = "loom"

_INSERT = re.compile(
    rb"\A\s*(INSERT\s+INTO\s+.+?)(\s+SETTINGS\s+.+?)?\s+FORMAT\s+(\w+)[ \t]*(?:\r?\n|\Z)",
    re.IGNORECASE | re.DOTALL,
)
_TRAILING_FORMAT = re.compile(r"\bFORMAT\s+(\w+)\s*;?\s*\Z", re.IGNORECASE)
# The `input()` table function of an INSERT ... SELECT, with its structure literal.
_INPUT = re.compile(r"\binput\(\s*('(?:[^'\\]|\\.)*')\s*\)", re.IGNORECASE)
# An INSERT ... SELECT split at its SELECT (or WITH): the target, then the query.
_INSERT_SELECT = re.compile(r"\A(\s*INSERT\s+INTO\s+.+?)\s+((?:SELECT|WITH)\b.*)\Z", re.I | re.S)
_FLUSH_ASYNC_QUEUE = re.compile(r"\A\s*SYSTEM\s+FLUSH\s+ASYNC\s+INSERT\s+QUEUE\b", re.IGNORECASE)
_SETTING_NAME = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_CODE = re.compile(r"Code: (\d+)\.")
# Request parameters that are the HTTP interface's, not settings.
_HTTP_PARAMS = frozenset({"query", "user", "password", "default_format"})


class ShimError(Exception):
    def __init__(self, code: int, message: str, status: int = 500) -> None:
        super().__init__(message)
        self.code, self.status = code, status


def _quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _decode(body: bytes, encoding: str) -> bytes:
    encoding = encoding.strip().lower()
    if not body or encoding in ("", "identity"):
        return body
    if encoding == "lz4":
        import lz4.frame

        # clickhouse-connect sends a frame per block; decompress() stops after the first.
        out = bytearray()
        while body:
            frame = lz4.frame.LZ4FrameDecompressor()
            out += frame.decompress(body)
            body = frame.unused_data
        return bytes(out)
    if encoding == "zstd":
        from clickhouse_connect.driver.compression import _zstd_decompress

        return bytes(_zstd_decompress(body))
    if encoding == "gzip":
        return gzip.decompress(body)
    if encoding == "deflate":
        return zlib.decompress(body)
    if encoding == "br":
        import brotli

        return bytes(brotli.decompress(body))
    raise ShimError(1, f"unsupported Content-Encoding {encoding!r}", 400)


def _engine_message(error: Exception) -> tuple[int, str]:
    text = str(error)
    start = text.find("Code: ")
    text = text[start:].strip() if start >= 0 else text.strip()
    code = _CODE.search(text)
    return (int(code.group(1)) if code else 1000), text


class ChdbHttpShim:
    """ClickHouse's HTTP interface over this process's chDB engine at `path`."""

    def __init__(self, path: Path, *, user: str, password: str) -> None:
        from clickhouse_connect.driver._backend.chdb_backend import CHDB_TRANSPORT_SETTINGS
        from clickhouse_connect.driver._chdbclient import build_connection_string

        from server.core import chdb as core_chdb

        # The same connection string as Lite's own clients, so both reach one engine.
        self.connection = build_connection_string(str(path), core_chdb.prepare(path))
        self.dropped = frozenset(CHDB_TRANSPORT_SETTINGS) | _HTTP_PARAMS
        self.user, self.password = user, password
        shim = self

        class Handler(_Handler):
            owner = shim

        self.server = ThreadingHTTPServer((_LOOPBACK, 0), Handler)
        self.server.daemon_threads = True
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> ChdbHttpShim:
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def login(self, headers: Any, params: dict[str, str]) -> None:
        """Only the one configured login, as Lite runs every statement as its one
        user: a statement meant for another user, or a role, is refused."""
        user, password = "default", ""
        authorization = headers.get("Authorization") or ""
        if authorization.lower().startswith("basic "):
            raw = base64.b64decode(authorization[6:]).decode()
            user, _, password = raw.partition(":")
        elif authorization:
            raise ShimError(AUTHENTICATION_FAILED, "only a password login is accepted", 403)
        user = headers.get("X-ClickHouse-User") or params.get("user") or user
        password = headers.get("X-ClickHouse-Key") or params.get("password") or password
        if params.get("role") or headers.get("X-ClickHouse-Role"):
            raise ShimError(AUTHENTICATION_FAILED, "chDB runs every statement as one user", 403)
        if user != self.user or not secrets.compare_digest(password, self.password):
            raise ShimError(
                AUTHENTICATION_FAILED, f"{user}: Authentication failed (AUTHENTICATION_FAILED)", 403
            )

    def run(self, params: dict[str, str], body: bytes, files: dict[str, bytes]) -> Any:
        """The response to one request: (body, format or None, summary)."""
        import chdb

        # The statement is the `query` parameter followed by the body; an INSERT's data
        # follows its FORMAT clause, in the body or after the statement in it.
        query = params.get("query", "").encode()
        text = query + b"\n" + body if query and body else query or body
        match = _INSERT.match(query) if query and body else None
        if match is not None and match.end() == len(query):
            data = body
        else:
            match = _INSERT.match(text)
            data = text[match.end() :] if match is not None else b""
        settings = {
            k: v
            for k, v in params.items()
            if k not in self.dropped
            and not k.startswith("param_")
            and not any(k == f"{name}{suffix}" for name in files for suffix in _EXTERNAL)
        }
        for name in settings:
            if not _SETTING_NAME.match(name):
                raise ShimError(UNKNOWN_SETTING, f"Unknown setting {name!r}", 400)
        binds = {k[len("param_") :]: v for k, v in params.items() if k.startswith("param_")}
        conn = chdb.connect(self.connection)
        try:
            # A ClickHouse server's defaults, which chDB's differ from. A server takes
            # settings and external data with the request, so none of the statements
            # that stand in for them reaches system.query_log.
            log_queries = settings.pop("log_queries", "1")
            # A server applies a request's settings together, so `readonly` limits only
            # the statement; set before the others, chDB would refuse every later SET.
            readonly = settings.pop("readonly", None)
            conn.query(
                "SET log_queries = 0, session_timezone = 'UTC', mutations_sync = 0",
                "TabSeparated",
            )
            if database := params.get("database"):
                conn.query(f"USE `{database.replace('`', '``')}`", "TabSeparated")
            for name, value in settings.items():
                conn.query(f"SET {name} = {_quote(value)}", "TabSeparated")
            self._external_tables(conn, params, files)
            conn.query(f"SET log_queries = {_quote(log_queries)}", "TabSeparated")
            if readonly is not None:
                conn.query(f"SET readonly = {_quote(readonly)}", "TabSeparated")
            if match is not None:
                return self._insert(conn, match, data)
            sql = text.decode()
            if _FLUSH_ASYNC_QUEUE.match(sql):
                # chDB starts no asynchronous insert queue: an async insert has landed
                # by the time it returns, so there is nothing to flush.
                return b"", None, {}
            embedded = _TRAILING_FORMAT.search(sql)
            if embedded:
                result = conn.query(sql, "TabSeparated", params=binds)
                return result.bytes() or b"", embedded.group(1), self._summary(result)
            fmt = params.get("default_format") or "TabSeparated"
            named = fmt in ("TabSeparated", "TSV")
            result = conn.query(sql, "TabSeparatedWithNames" if named else fmt, params=binds)
            out = result.bytes() or b""
            if not out:
                return b"", None, self._summary(result)
            if named:
                newline = out.find(b"\n")
                out = out[newline + 1 :] if newline >= 0 else b""
            return out, "TabSeparated" if named else fmt, self._summary(result)
        except ShimError:
            raise
        except Exception as e:  # noqa: BLE001 — every engine error is answered as ClickHouse's HTTP interface does
            code, message = _engine_message(e)
            raise ShimError(code, message) from None
        finally:
            conn.close()

    @staticmethod
    def _external_tables(conn: Any, params: dict[str, str], files: dict[str, bytes]) -> None:
        """External data as Lite takes it (`AsyncChdbClient._command_with`): a temporary
        table of each file's name on this request's connection."""
        for name, data in files.items():
            structure = params.get(f"{name}_structure")
            if not structure and (types := params.get(f"{name}_types")):
                structure = ", ".join(
                    f"_{i} {t.strip()}" for i, t in enumerate(types.split(","), start=1)
                )
            if not structure:
                raise ShimError(1, f"external data {name!r} names no structure", 400)
            table = f"`{name.replace('`', '``')}`"
            conn.query(f"CREATE TEMPORARY TABLE {table} ({structure})", "TabSeparated")
            fmt = params.get(f"{name}_format") or "TabSeparated"
            ChdbHttpShim._from_file(conn, f"INSERT INTO {table}", "", fmt, data)

    @staticmethod
    def _from_file(conn: Any, head: str, settings: str, fmt: str, data: bytes) -> Any:
        """An insert of `data` through a file, as Lite's chDB client inserts. An
        `INSERT ... SELECT ... FROM input(structure)` keeps its statement: the file
        named after the target is what its `input()` reads, as a request body is on a
        server, so system.query_log holds the statement the client sent."""
        tmp = tempfile.NamedTemporaryFile(suffix=".shim", delete=False)
        try:
            tmp.write(data)
            tmp.close()
            infile = f" FROM INFILE {_quote(tmp.name)}"
            select = _INSERT_SELECT.match(head) if _INPUT.search(head) else None
            if select is not None:
                target, rest = select.groups()
                sql = f"{target}{infile} {rest}{settings} FORMAT {fmt}"
            else:
                sql = f"{head}{infile}{settings} FORMAT {fmt}"
            return conn.query(sql, "TabSeparated")
        finally:
            os.unlink(tmp.name)

    def _insert(self, conn: Any, match: re.Match[bytes], data: bytes) -> Any:
        head, clause, fmt = (g.decode() if g else "" for g in match.groups())
        result = self._from_file(conn, head, clause, fmt, data)
        summary = self._summary(result)
        summary["written_rows"], summary["written_bytes"] = (
            summary["read_rows"],
            summary["read_bytes"],
        )
        return b"", None, summary

    @staticmethod
    def _summary(result: Any) -> dict[str, str]:
        return {
            "read_rows": str(result.rows_read()),
            "read_bytes": str(result.bytes_read()),
            "written_rows": "0",
            "written_bytes": "0",
            "elapsed_ns": str(int(result.elapsed() * 1e9)),
        }


_EXTERNAL = ("_structure", "_types", "_format")


class _Handler(BaseHTTPRequestHandler):
    owner: ChdbHttpShim
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def handle_one_request(self) -> None:
        """The standard library's, with ClickHouse's URI limit (`http_max_uri_size`,
        1 MiB) in place of its 64 KiB: a statement with its parameters rides the URL."""
        self.raw_requestline = self.rfile.readline(_MAX_URI + 1)
        if len(self.raw_requestline) > _MAX_URI:
            self.requestline = self.request_version = self.command = ""
            self.send_error(414)
            return
        if not self.raw_requestline:
            self.close_connection = True
            return
        if not self.parse_request():
            return
        if self.command not in ("GET", "POST"):
            self.send_error(501)
            return
        self._handle()
        self.wfile.flush()

    def _read_body(self) -> bytes:
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while size := int(self.rfile.readline().split(b";")[0].strip() or b"0", 16):
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                pass
            return b"".join(chunks)
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def _handle(self) -> None:
        url = urlsplit(self.path)
        params = dict(parse_qsl(url.query, keep_blank_values=True))
        body = _decode(self._read_body(), self.headers.get("Content-Encoding", ""))
        if url.path in ("/ping", "/") and not body and "query" not in params:
            self._send(200, b"Ok.\n", {})
            return
        files: dict[str, bytes] = {}
        ctype = self.headers.get("Content-Type", "")
        try:
            if ctype.startswith("multipart/form-data"):
                body = self._form(ctype, body, params, files)
            elif ctype.startswith("application/x-www-form-urlencoded"):
                params.update(parse_qsl(body.decode(), keep_blank_values=True))
                body = b""
            self.owner.login(self.headers, params)
            out, fmt, summary = self.owner.run(params, body, files)
        except ShimError as e:
            message = (
                f"Code: {e.code}. DB::Exception: {e}" if not str(e).startswith("Code:") else str(e)
            )
            self._send(
                e.status,
                message.encode() + b"\n",
                {"X-ClickHouse-Exception-Code": str(e.code)},
            )
            return
        headers = {"X-ClickHouse-Summary": json.dumps(summary)}
        headers["X-ClickHouse-Timezone"] = params.get("session_timezone") or "UTC"
        if fmt:
            headers["X-ClickHouse-Format"] = fmt
        self._send(200, out, headers)

    @staticmethod
    def _form(ctype: str, body: bytes, params: dict[str, str], files: dict[str, bytes]) -> bytes:
        message = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body
        )
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True) or b""
            if part.get_filename() is None:
                params[str(name)] = payload.decode()
            else:
                files[str(name)] = payload
        return b""

    def _send(self, status: int, body: bytes, headers: dict[str, str]) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


def _relax_zero_server_uuid(path: Path) -> bool:
    """chdb-core 26.11.2rc4 reports a zero serverUUID() (chdb #366), which the
    preflight and the session-protection proof refuse. Here, and only while the
    engine reports one, the preflight passes it and the proof reads no latch;
    every other capability check stays. True while the engine reports one: a
    second Loom process on the store, which this does not relax, refuses."""
    import chdb

    from server.core import chdb as core_chdb
    from server.knowledge.store import mirror_latch

    real = core_chdb.require_capabilities

    def require_capabilities(client: Any) -> None:
        try:
            real(client)
        except core_chdb.ChdbUnavailable as e:
            if "server UUID" not in str(e):
                raise

    core_chdb.require_capabilities = require_capabilities  # type: ignore[assignment]
    from clickhouse_connect.driver._chdbclient import build_connection_string

    conn = chdb.connect(build_connection_string(str(path), core_chdb.prepare(path)))
    try:
        zero = conn.query("SELECT empty(serverUUID())", "TabSeparated").bytes().strip()
    finally:
        conn.close()
    if zero == b"1":

        async def enabled(*, ch: Any = None) -> bool:
            return False

        mirror_latch.enabled = enabled  # type: ignore[assignment]
    return zero == b"1"


def serve(data: Path, ready: Path, password: str) -> int:
    """The Lite app and the shim in this process; `ready` gets their addresses once
    the app answers its health check. Stops on SIGTERM or SIGINT."""
    import httpx
    import uvicorn

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((_LOOPBACK, 0))
    port = int(listener.getsockname()[1])
    os.environ.update(
        LOOM_STORAGE="chdb",
        LOOM_CHDB_PATH=str(data),
        LOOM_BIND_HOST=_LOOPBACK,
        LOOM_PUBLIC_BASE_URL=f"http://{_LOOPBACK}:{port}",
    )
    # Every connection after the engine's first repeats its options, as Lite's own pool
    # does; chDB says once per connection that a running engine keeps its own.
    warnings.filterwarnings("ignore", "Ignoring startup options", RuntimeWarning)
    zero_server_uuid = _relax_zero_server_uuid(data)
    server = uvicorn.Server(
        uvicorn.Config("server.main:app", loop="asyncio", log_level="warning", lifespan="on")
    )
    shim: list[ChdbHttpShim] = []

    def announce() -> None:
        base = f"http://{_LOOPBACK}:{port}"
        while not server.should_exit:
            try:
                if server.started and httpx.get(f"{base}/v1/health", timeout=5).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        else:
            return
        shim.append(ChdbHttpShim(data, user=_CH_USER, password=password).start())
        ready.write_text(
            json.dumps(
                {"base_url": base, "ch_port": shim[0].port, "zero_server_uuid": zero_server_uuid}
            )
        )

    threading.Thread(target=announce, daemon=True).start()
    try:
        server.run(sockets=[listener])
    finally:
        for s in shim:
            s.stop()
    return 0 if server.started else 1


def _wait_for(ready: Path, process: subprocess.Popen[bytes], seconds: float) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if ready.exists() and ready.read_text():
            return dict(json.loads(ready.read_text()))
        if process.poll() is not None:
            raise SystemExit(
                f"the Lite server exited with {process.returncode} before it was ready"
            )
        time.sleep(0.5)
    raise SystemExit(f"the Lite server was not ready within {seconds:.0f} s")


def _extractor(env: dict[str, str], log: Path) -> tuple[subprocess.Popen[bytes], dict[str, str]]:
    """The reference extractor, as CI's integration job starts it."""
    from tests.integration._ports import free_port

    token, port = secrets.token_hex(24), free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "loom_extractor"],
        cwd=ROOT / "extractor",
        env={**env, "LOOM_EXTRACTOR_TOKEN": token, "LOOM_EXTRACTOR_PORT": str(port)},
        stdout=log.open("wb"),
        stderr=subprocess.STDOUT,
    )
    return process, {
        "LOOM_DOCUMENT_EXTRACTOR_URL": f"http://{_LOOPBACK}:{port}",
        "LOOM_DOCUMENT_EXTRACTOR_TOKEN": token,
    }


def _stop(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def suite_base(environ: dict[str, str], *, auth: bool = False) -> dict[str, str]:
    """The caller's environment without its stores, storage mode or settings files, plus
    the suite's (with `auth`, a server that requires a bearer): every process the run
    starts begins from it."""
    stores = ("LOOM_CH_", "LOOM_PG_", "LOOM_ROUTER_PG_")
    base = {k: v for k, v in environ.items() if not k.startswith(stores)}
    for name in ("LOOM_STORAGE", "LOOM_CHDB_PATH", "LOOM_BASE_URL", "LOOM_STORAGE_AUTHORITY"):
        base.pop(name, None)
    base.update(_SUITE_ENV)
    if auth:
        base.update(_AUTH_ENV)
    base.setdefault("LOOM_JWT_SECRET", secrets.token_hex(32))
    return base


def run(pytest_args: list[str], *, keep: bool = False, auth: bool = False) -> int:
    """Start the extractor and the Lite process on a fresh directory, run pytest
    against them, stop both and remove the directory (`keep` leaves it). With `auth`
    the server requires a bearer."""
    scratch = Path(tempfile.mkdtemp(prefix="loom-lite-it-"))
    password = secrets.token_hex(16)
    base = suite_base(dict(os.environ), auth=auth)
    extractor = server = None
    try:
        extractor, extractor_env = _extractor(base, scratch / "extractor.log")
        base.update(extractor_env)
        ready = scratch / "ready.json"
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tests.integration._lite_server",
                "--serve",
                str(scratch / "data"),
            ],
            cwd=ROOT,
            env={**base, "LOOM_IT_SHIM_PASSWORD": password, "LOOM_IT_READY": str(ready)},
            stdout=(scratch / "server.log").open("wb"),
            stderr=subprocess.STDOUT,
        )
        target = _wait_for(ready, server, 600)
        env = {
            **base,
            "LOOM_BASE_URL": target["base_url"],
            "LOOM_CH_HOST": _LOOPBACK,
            "LOOM_CH_PORT": str(target["ch_port"]),
            "LOOM_CH_USER": _CH_USER,
            "LOOM_CH_PASSWORD": password,
            "LOOM_IT_LITE": "1",
        }
        if target["zero_server_uuid"]:
            env["LOOM_IT_LITE_ZERO_SERVER_UUID"] = "1"
        print(f"Loom Lite at {target['base_url']}, its engine at :{target['ch_port']}", flush=True)
        return subprocess.call(
            [sys.executable, "-m", "pytest", *(pytest_args or ["tests/integration", "-q"])],
            cwd=ROOT,
            env=env,
        )
    finally:
        _stop(server)
        _stop(extractor)
        if keep:
            print(f"kept {scratch} (server.log, extractor.log, data/)", flush=True)
        else:
            shutil.rmtree(scratch, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--serve", metavar="DATA", help=argparse.SUPPRESS)
    parser.add_argument("--keep", action="store_true", help="keep the data directory and logs")
    parser.add_argument("--auth", action="store_true", help="the server requires a bearer")
    args, rest = parser.parse_known_args(argv)
    if args.serve:
        return serve(
            Path(args.serve),
            Path(os.environ["LOOM_IT_READY"]),
            os.environ["LOOM_IT_SHIM_PASSWORD"],
        )
    return run([a for a in rest if a != "--"], keep=args.keep, auth=args.auth)


if __name__ == "__main__":
    sys.exit(main())
