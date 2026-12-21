"""Loom's store on embedded chDB (`LOOM_STORAGE=chdb`, Loom Lite): the ClickHouse engine
inside the server's own process, with its data under `LOOM_CHDB_PATH`.

Only the transport changes. Every statement still goes through `server.core.ch` and
clickhouse-connect's codec: clickhouse-connect's chDB client reads Native output and
writes Native inserts exactly as its HTTP client does. That client has no async form,
so `AsyncChdbClient` runs it on worker threads for the async client in
`server.core.ch`; the migration runner and the preflight use it directly
(`sync_client`).

The engine runs a single-node Keeper of its own (`embedded_keeper=1`) with its log and
snapshots under the data directory, so KeeperMap leases and claims behave as on a
server and survive a crash. chDB lets one process open a directory: a second
`loom lite` on the same path is refused by the engine (`DIRECTORY_LOCKED`).

chDB takes no `query_id`: the engine names each statement itself. `AsyncChdbClient`
sends the id as the custom setting `loom_query_id` instead (the caller's `query_id`, or
a fresh one), which `system.processes` and `system.query_log` show in `Settings`, and
by which a cancelled caller's statement is killed.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import io
import logging
import shutil
import tempfile
import threading
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC
from pathlib import Path
from typing import Any, cast

from clickhouse_connect.driver.exceptions import ProgrammingError

from server.core.ch_errors import error_code
from server.core.errors import caller_text
from server.settings import settings

log = logging.getLogger(__name__)

# The first chdb-core release with the embedded Keeper and, on macOS, the ICU and
# stemming functions the schema uses (lowerUTF8, stem).
MIN_CHDB_CORE = "26.11.2"

# The system logs Loom reads (system.query_log, system.part_log), kept as long as the
# server keeps them (deploy/clickhouse-config/system_logs.xml). chDB enables none
# without a configuration file. `loom_` custom settings carry the statement id
# (`QUERY_ID`). chDB runs 2 threads in each background pool. The merge pool rewrites
# every part an erasure's mutations change; a server from 4 GiB of memory up runs 16.
# The schedule pool runs periodic tasks, among them each table's task that hands its
# next merge or mutation to the merge pool.
_CONFIG = """<clickhouse>
    <custom_settings_prefixes>loom_</custom_settings_prefixes>
    <background_pool_size>16</background_pool_size>
    <background_schedule_pool_size>16</background_schedule_pool_size>
    <query_log>
        <database>system</database>
        <table>query_log</table>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </query_log>
    <part_log>
        <database>system</database>
        <table>part_log</table>
        <ttl>event_date + INTERVAL 30 DAY DELETE</ttl>
    </part_log>
</clickhouse>
"""

# A chDB connection's code for "another process holds this directory".
DIRECTORY_LOCKED = 76
# KILL QUERY's code when no statement matches.
NOTHING_TO_KILL = 785
# The custom setting that carries a statement's id: chDB drops `query_id`.
QUERY_ID = "loom_query_id"
# How often a kill looks again for a statement that has not shown in system.processes.
_KILL_RETRY_S = 0.05  # not a setting: a pause inside one cancel, which ends when the statement does
_KILL_SQL = f"KILL QUERY WHERE Settings['{QUERY_ID}'] = {{id:String}} ASYNC"

# The directory this process's temporary files go to, once a connection holds the engine.
_temp_lock = threading.Lock()
_temp_dir: Path | None = None


class ChdbUnavailable(RuntimeError):
    """The installed chDB cannot run Loom: missing, or older than `MIN_CHDB_CORE`.
    `reason` is the message, in Loom's words: it quotes no engine text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def data_path() -> Path:
    return Path(settings.chdb_path).expanduser().resolve()


def prepare(path: Path) -> dict[str, Any]:
    """Make `path` ready for the engine and return its chDB options.

    chDB keeps its `system` database in memory unless `metadata/system.sql` exists, so
    the system logs, which are MergeTree tables under the directory, would start empty
    at every open. A fresh directory gets the file the server writes, and its `system`
    database persists like a server's."""
    path.mkdir(parents=True, exist_ok=True)
    metadata = path / "metadata"
    system_sql = metadata / "system.sql"
    if not system_sql.exists() and not (path / "data" / "system").exists():
        metadata.mkdir(exist_ok=True)
        system_sql.write_text(f"ATTACH DATABASE _ UUID '{uuid.uuid4()}'\nENGINE = Atomic\n")
    config = path / "loom-lite.xml"
    if not config.exists() or config.read_text() != _CONFIG:
        config.write_text(_CONFIG)
    return {"embedded_keeper": 1, "config-file": str(config)}


def sync_client(
    *, database: str | None = None, client_settings: dict[str, Any] | None = None
) -> Any:
    """A clickhouse-connect client on the chDB engine at `LOOM_CHDB_PATH`, with its own
    connection (and session) to it. The first client in a process starts the engine."""
    try:
        import chdb  # noqa: F401 — clickhouse-connect imports it lazily; fail here with the fix
        import clickhouse_connect
    except ImportError:
        raise ChdbUnavailable(
            f"LOOM_STORAGE=chdb needs chdb-core {MIN_CHDB_CORE} or later: "
            f"pip install 'chdb-core>={MIN_CHDB_CORE}'"
        ) from None
    path = data_path()
    try:
        client = clickhouse_connect.get_client(
            interface="chdb",
            path=str(path),
            chdb_options=prepare(path),
            database=database or None,
            # chDB's mutations_sync is 1, which makes every ALTER UPDATE or DELETE
            # wait for its mutation; a ClickHouse server's is 0.
            settings={"session_timezone": "UTC", "mutations_sync": 0, **(client_settings or {})},
        )
    except Exception as e:
        if (refusal := _start_refusal(e, path)) is not None:
            raise refusal from None
        raise
    # UTC whatever the host's zone, as server.core.ch pins the HTTP client.
    client.server_tz = UTC
    _keep_temporary_files_in(path)
    return client


def _start_refusal(e: BaseException, path: Path) -> ChdbUnavailable | None:
    """What a failed start means when the engine's text names a cause Loom knows, else
    None. The text is read here and kept nowhere."""
    text = str(e)
    if f"Code: {DIRECTORY_LOCKED}." in text:
        return ChdbUnavailable(
            f"another process has {path} open: Loom Lite is already running there"
        )
    # The driver includes the connection string, with embedded_keeper=1, in every
    # open failure. Only an unrecognized option points to an older engine.
    if "Unknown option" in text:
        return ChdbUnavailable(
            f"the installed chDB has no embedded Keeper: pip install 'chdb-core>={MIN_CHDB_CORE}'"
        )
    return None


def _keep_temporary_files_in(path: Path) -> None:
    """Put this process's temporary files in `tmp` under the data directory, owner-only.
    clickhouse-connect writes each insert to a temporary file the engine then reads
    (`INSERT ... FROM INFILE`): in the system's temporary directory, rows a crash left
    behind would sit outside the data directory, where erasure never reaches. What a
    crash left in `tmp` is removed here, once per process: a connection holds the
    directory, so no other process writes there."""
    global _temp_dir
    tmp = path / "tmp"
    with _temp_lock:
        if _temp_dir == tmp:
            return
        tmp.mkdir(mode=0o700, exist_ok=True)
        tmp.chmod(0o700)
        for left in tmp.iterdir():
            if left.is_dir() and not left.is_symlink():
                shutil.rmtree(left)
            else:
                left.unlink(missing_ok=True)
        tempfile.tempdir = str(tmp)
        _temp_dir = tmp


def require_capabilities(client: Any) -> None:
    """Refuse an engine that lacks what Loom uses: the stemming and Unicode case
    functions, a Keeper for KeeperMap, and the server UUID with which the
    session-protection proof shows its statements reached one server
    (`server.knowledge.store.mirror_latch`), which refuses a zero one."""
    try:
        client.query("SELECT stem('running', 'english'), lowerUTF8('Ä')")
    except Exception as e:  # noqa: BLE001 — any refusal means the same fix
        log.error("chDB refused stem() or lowerUTF8(): %s", str(e)[:300])
        raise ChdbUnavailable(
            f"the installed chDB lacks stem() or lowerUTF8() ({caller_text(e)}; the line logged "
            f"before this has the engine's text): pip install 'chdb-core>={MIN_CHDB_CORE}'"
        ) from None
    rows = client.query(
        "SELECT count() FROM system.tables "
        "WHERE database = 'system' AND name = 'zookeeper_connection'"
    ).result_rows
    if not rows or not rows[0][0]:
        raise ChdbUnavailable(
            f"the chDB engine started without its Keeper: pip install 'chdb-core>={MIN_CHDB_CORE}'"
        )
    server_uuid = client.query("SELECT serverUUID()").result_rows[0][0]
    if not uuid.UUID(str(server_uuid)).int:
        raise ChdbUnavailable(
            f"the installed chDB reports no server UUID: pip install 'chdb-core>={MIN_CHDB_CORE}'"
        )


def _as_its_one_user(kwargs: dict[str, Any]) -> None:
    """Refuse a statement sent with a login (`transport_settings`, the analyst user's or
    `LOOM_CH_READER_USER`'s): chDB ignores it and would run the statement with its one
    user's rights, past the other user's grants and row policies."""
    if kwargs.get("transport_settings"):
        raise ChdbUnavailable("chDB runs every statement as one ClickHouse user")


def _with_query_id(settings: dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    """A statement's settings with its id as `QUERY_ID`, and the id: the caller's
    `query_id`, which chDB drops, or a fresh one."""
    own = dict(settings or {})
    query_id = own[QUERY_ID] = str(own.get("query_id") or uuid.uuid4().hex)
    return own, query_id


class _Statement:
    """One call's statement as a kill finds it: the id it carries, whether its caller
    stopped waiting, and whether it has ended."""

    __slots__ = ("cancelled", "ended", "query_id")

    def __init__(self, query_id: str) -> None:
        self.query_id = query_id
        self.cancelled = False
        self.ended = threading.Event()


def _as_stored(value: str) -> str:
    """A custom setting's value as `system.processes` shows it: the quoted literal
    clickhouse-connect sends."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _closed_client() -> ProgrammingError:
    """What a statement on a closed `AsyncChdbClient` raises: a closed chDB connection's
    own error, so one that starts after the close fails as one that ran into it."""
    return ProgrammingError("The client has been closed")


class AsyncChdbClient:
    """The part of clickhouse-connect's AsyncClient that `server.core.ch` calls, over its
    synchronous chDB client. Each call takes an idle client, each one a chDB connection
    with its own session, and runs on a worker thread, so the event loop never waits on
    the engine and up to `size` statements run side by side.

    A caller that is cancelled stops waiting at once, and its statement is killed by its
    `QUERY_ID` from a connection kept for kills, since every worker thread may be busy;
    a statement still waiting for a thread never runs. Its slot frees when it ends. A
    stream runs on a connection of its own, closed with the stream.

    A close takes every open connection, those with a statement running among them, and
    no connection is handed out or kept idle after it: a statement that has not taken a
    thread fails as on a closed client. A stream keeps its own connection, closed with
    the stream."""

    def __init__(
        self,
        *,
        size: int,
        database: str | None = None,
        client_settings: dict[str, Any] | None = None,
    ) -> None:
        self._size = size if size > 0 else 32
        self._database = database
        self._settings = dict(client_settings or {})
        # Guards `_idle`, `_open` and `_closed` across the worker threads and the close.
        self._lock = threading.Lock()
        self._idle: deque[Any] = deque()
        self._open: list[Any] = []
        self._gate = asyncio.Semaphore(self._size)
        self._pool = ThreadPoolExecutor(max_workers=self._size, thread_name_prefix="chdb")
        self._killer: ThreadPoolExecutor | None = None
        self._kill_client: Any = None
        self._closed = False
        self.server_tz = UTC

    def _client(self) -> Any:
        """An idle client, or a new connection (on the calling worker thread)."""
        with self._lock:
            if self._closed:
                raise _closed_client()
            if self._idle:
                return self._idle.popleft()
        client = sync_client(database=self._database, client_settings=self._settings)
        with self._lock:
            if not self._closed:
                self._open.append(client)
                return client
        # The close ran while this connection opened, so it took no list that holds it.
        client.close()
        raise _closed_client()

    def _put_back(self, client: Any) -> None:
        """Idle again, unless a close took it with the other open connections."""
        with self._lock:
            if not self._closed:
                self._idle.append(client)

    async def _run(
        self,
        fn: Callable[[], Any],
        executor: ThreadPoolExecutor | None = None,
        statement: _Statement | None = None,
    ) -> Any:
        if self._closed:
            raise _closed_client()
        await self._gate.acquire()
        if self._closed:  # closed while this statement waited for a slot
            self._gate.release()
            raise _closed_client()

        def run() -> Any:
            if statement is None:
                return fn()
            try:
                return None if statement.cancelled else fn()
            finally:
                statement.ended.set()

        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(executor or self._pool, contextvars.copy_context().run, run)
        future.add_done_callback(lambda _: self._gate.release())
        try:
            # Shielded: a cancelled caller must not free the slot while its statement runs.
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            if statement is not None and not future.done():
                statement.cancelled = True
                self._kill(statement)
            raise

    def _kill(self, statement: _Statement) -> None:
        if self._closed:
            return
        if self._killer is None:
            self._killer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chdb-kill")
        self._killer.submit(self._kill_now, statement)

    def _kill_now(self, statement: _Statement) -> None:
        """KILL QUERY the statement; until it shows in system.processes, look again
        while it has not ended."""
        params = {"id": _as_stored(statement.query_id)}
        wait = 0.0
        try:
            if self._kill_client is None:
                self._kill_client = sync_client(database=self._database)
            while not statement.ended.wait(wait):
                try:
                    self._kill_client.command(_KILL_SQL, parameters=params)
                    return
                except Exception as e:
                    if error_code(e) != NOTHING_TO_KILL:
                        raise
                wait = _KILL_RETRY_S
        except Exception as e:  # noqa: BLE001 — a failed kill leaves the statement to its time limit
            log.warning("could not kill a cancelled chDB statement: %s", str(e)[:200])

    async def _call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        _as_its_one_user(kwargs)
        if name == "data_insert":
            # The insert context carries the statement's settings.
            context = args[0]
            context.settings, query_id = _with_query_id(context.settings)
        else:
            kwargs["settings"], query_id = _with_query_id(kwargs.get("settings"))
        statement = _Statement(query_id)

        def call() -> Any:
            client = self._client()
            try:
                return getattr(client, name)(*args, **kwargs)
            finally:
                self._put_back(client)

        return await self._run(call, statement=statement)

    async def query(self, *args: Any, external_data: Any = None, **kwargs: Any) -> Any:
        return await self._call_reading("query", external_data, args, kwargs)

    async def command(self, *args: Any, external_data: Any = None, **kwargs: Any) -> Any:
        return await self._call_reading("command", external_data, args, kwargs)

    async def _call_reading(
        self, name: str, external_data: Any, args: Any, kwargs: dict[str, Any]
    ) -> Any:
        if external_data is None:
            return await self._call(name, *args, **kwargs)
        _as_its_one_user(kwargs)
        kwargs["settings"], query_id = _with_query_id(kwargs.get("settings"))
        return await self._run(
            functools.partial(self._with_tables, name, external_data, args, kwargs),
            statement=_Statement(query_id),
        )

    def _with_tables(self, name: str, external_data: Any, args: Any, kwargs: dict[str, Any]) -> Any:
        """`query` or `command` reading `external_data`, which chDB does not take: each
        file is a temporary table of its name in this connection's session while the
        statement runs. They are made under the statement's settings without `readonly`:
        chDB sets a command's settings on the session, and a session made read-only cannot
        be set back."""
        from clickhouse_connect.driver.binding import quote_identifier

        client = self._client()
        settings = {k: v for k, v in kwargs["settings"].items() if k != "readonly"}
        made: list[str] = []
        try:
            for file in external_data.files:
                if not file.structure:
                    raise ValueError(f"external data {file.name!r} names no structure")
                table = quote_identifier(file.name)
                client.command(
                    f"CREATE TEMPORARY TABLE {table} ({file.structure})", settings=settings
                )
                made.append(table)
                insert = f"INSERT INTO {table} FORMAT {file.fmt or 'TabSeparated'}"
                client.command(insert, data=file.data, settings=settings)
            return getattr(client, name)(*args, **kwargs)
        finally:
            self._release(client, made)

    async def fenced_insert(
        self,
        table: str,
        data: list[list[Any]],
        *,
        column_names: list[str],
        column_type_names: list[str],
        condition: str,
        settings: dict[str, Any],
    ) -> Any:
        """`INSERT INTO table (cols) SELECT cols FROM input(...) WHERE condition` with
        `data` as its input, as `server.core.ch` sends a guarded batch to a server.
        chDB has no request body for `input()` to read, and its data insert replaces a
        first block's own statement with a plain INSERT, which would drop the guard. So
        the rows go to a temporary table on one connection, and the statement selects
        them from it: the guard is judged when that statement starts, as on a server.
        Each of its statements carries the caller's `query_id` as `QUERY_ID`, so a kill
        and the carry find the one running (`server.core.rmt_carry`), and a caller
        cancelled while its rows are staged never runs the INSERT."""
        settings, query_id = _with_query_id(settings)
        statement = _Statement(query_id)
        return await self._run(
            functools.partial(
                self._fenced_insert,
                statement,
                table,
                data,
                column_names,
                column_type_names,
                condition,
                settings,
            ),
            statement=statement,
        )

    def _fenced_insert(
        self,
        statement: _Statement,
        table: str,
        data: list[list[Any]],
        column_names: list[str],
        column_type_names: list[str],
        condition: str,
        settings: dict[str, Any],
    ) -> Any:
        from clickhouse_connect.driver.binding import quote_identifier

        staged = "_loom_fenced_rows"
        cols = ", ".join(quote_identifier(c) for c in column_names)
        structure = ", ".join(
            f"{quote_identifier(c)} {t}"
            for c, t in zip(column_names, column_type_names, strict=True)
        )
        client = self._client()
        try:
            # Staged under the call's id too, so a kill or the carry finds it while it runs.
            # A kill ends at the first statement it matches: each step after it looks.
            client.command(f"CREATE TEMPORARY TABLE {staged} ({structure})", settings=settings)
            if statement.cancelled:
                return None
            client.insert(
                staged,
                data,
                column_names=column_names,
                column_type_names=column_type_names,
                settings=settings,
            )
            if statement.cancelled:
                return None
            return client.command(
                f"INSERT INTO {table} ({cols}) SELECT {cols} FROM {staged} WHERE {condition}",
                settings=settings,
            )
        finally:
            # Even after a failed CREATE: one killed once it ran may have made the table.
            self._release(client, [staged])

    def _release(self, client: Any, tables: list[str]) -> None:
        """Back to the idle clients once `tables` (this connection's temporary tables)
        are dropped; a connection that may still hold one is closed, never reused."""
        try:
            for table in tables:
                client.command(f"DROP TEMPORARY TABLE IF EXISTS {table}")
        except Exception:  # noqa: BLE001 — a connection that may still hold a table is closed, never reused
            # A close may have taken it out already: a statement still running then
            # fails here, and its own error must reach the caller.
            with self._lock:
                if client in self._open:
                    self._open.remove(client)
            client.close()
        else:
            self._put_back(client)

    async def raw_query(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("raw_query", *args, **kwargs)

    async def insert(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("insert", *args, **kwargs)

    async def create_insert_context(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("create_insert_context", *args, **kwargs)

    async def data_insert(self, *args: Any, **kwargs: Any) -> Any:
        return await self._call("data_insert", *args, **kwargs)

    async def raw_stream(self, *args: Any, **kwargs: Any) -> Any:
        """The output as byte chunks, each engine block as the engine produces it. A stream
        runs on a connection of its own, and its own thread, until it closes: chDB reads a
        stream on the thread that opened it, and clickhouse-connect reads a statement that
        carries settings of its own whole before the first chunk, so the statement's
        settings are that connection's. A format outside clickhouse-connect's stream-safe
        list (Native, TSV, CSV, RowBinary, JSONEachRow), RawBLOB among them, is still read
        whole before its first chunk."""
        from clickhouse_connect.driver.common import StreamContext
        from clickhouse_connect.driver.types import Closable

        _as_its_one_user(kwargs)
        own, _ = _with_query_id(kwargs.pop("settings", None))
        own = {**self._settings, **own}
        thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chdb-stream")
        opened: list[Any] = []

        def open_stream() -> Any:
            client = sync_client(database=self._database, client_settings=own)
            opened.append(client)
            return client.raw_stream(*args, **kwargs)

        def close() -> None:
            for client in opened:
                client.close()  # its open stream first

        try:
            body = await self._run(open_stream, thread)
        except BaseException:
            # A cancelled open finishes on the thread, and the close runs after it there.
            thread.submit(close)
            thread.shutdown(wait=False)
            raise

        # A streamed body's read fills its whole size from the engine; `_pull` returns the
        # next block. A format read whole arrives as one BytesIO.
        read = functools.partial(body.read, 1 << 20) if isinstance(body, io.BytesIO) else body._pull

        async def chunks() -> AsyncIterator[bytes]:
            while chunk := await self._run(read, thread):
                yield chunk

        class _Source(Closable):
            """Closed on the stream's thread, after any read in flight there: `aclose`,
            which clickhouse-connect's async exit calls, waits without holding the loop."""

            shut = False

            def _submit_close(self) -> Future[None] | None:
                # Twice when a read fails: StreamContext closes, then its exit does.
                if self.shut:
                    return None
                self.shut = True
                closing = thread.submit(close)
                thread.shutdown(wait=False)
                return closing

            def close(self) -> None:
                self._submit_close()

            async def aclose(self) -> None:
                if (closing := self._submit_close()) is not None:
                    # Shielded: a second cancel must not drop the close it waits for.
                    await asyncio.shield(asyncio.wrap_future(closing))

        # An async generator, as clickhouse-connect's own async client passes; the hint
        # names only a sync one.
        return StreamContext(_Source(), cast(Any, chunks()))

    def set_client_setting(self, key: str, value: Any) -> None:
        self._settings[key] = value
        for client in self._open:
            client.set_client_setting(key, value)

    def get_client_setting(self, key: str) -> Any:
        return self._settings.get(key)

    async def close(self) -> None:
        """Close and wait until every connection has closed. A cancelled wait leaves the
        closes running: the connections were already taken from the client."""
        await asyncio.shield(asyncio.wrap_future(self._close_off_loop()))

    def _force_close(self) -> None:
        """Close without waiting, as `server.core.ch` drops a channel on the event loop."""
        self._close_off_loop()

    def _close_off_loop(self) -> Future[None]:
        """Take the open connections and close them on a thread of their own, since a
        chDB connection's close waits for the statement running on it."""
        open_ = self._shut()
        done: Future[None] = Future()
        if not open_:
            done.set_result(None)
            return done

        def close_each() -> None:
            # Every connection, even after one fails; one with a running statement closes
            # once it ends. A failure is logged, since a force close has no caller to tell.
            failed: Exception | None = None
            for client in open_:
                try:
                    client.close()
                except Exception as e:  # noqa: BLE001 — the connections after it must still close
                    log.warning("could not close a chDB connection: %s", str(e)[:200])
                    failed = failed or e
            if failed is None:
                done.set_result(None)
            else:
                done.set_exception(failed)  # close() raises it

        threading.Thread(target=close_each, name="chdb-close").start()
        return done

    def _shut(self) -> list[Any]:
        """Refuse every later statement and hand back the open connections to close.
        A statement already queued for a thread still runs there, and fails at once. A
        second close, such as a force close after a cut-short close, has nothing left."""
        with self._lock:
            if self._closed:
                return []
            self._closed = True
            open_, self._open = self._open, []
            self._idle.clear()
        self._pool.shutdown(wait=False)
        if self._killer is not None:
            # On the kill thread, after any kill it is running.
            self._killer.submit(self._close_kill_client)
            self._killer.shutdown(wait=False)
        return open_

    def _close_kill_client(self) -> None:
        client, self._kill_client = self._kill_client, None
        if client is not None:
            client.close()
