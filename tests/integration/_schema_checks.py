"""Helpers for the schema-check run tests: a TCP relay in front of the test's
ClickHouse that a test closes, opens again or stalls, a database with one table
and a read-only account that holds a grant on that table alone, and a database whose
tables, views, roles and accounts a measurement names case by case."""

from __future__ import annotations

import contextlib
import socket
import threading
import uuid
from collections.abc import Sequence
from typing import Any

from clickhouse_connect.driver.exceptions import DatabaseError

from server.core.ch_errors import error_code
from server.core.schema.preflight import ACCESS_DENIED
from tests.integration._resources import ch_client_from_env, ch_target


class Relay:
    """A TCP relay on a kernel-assigned local port, run in its own threads so that a
    second process reaches it too. `close` stops listening and drops the open
    connections; `open` listens again on the same port; `stall` accepts and relays
    nothing back. No ClickHouse is stopped."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._lock = threading.Lock()
        self._open: list[socket.socket] = []
        self._listener: socket.socket | None = None
        self._stalled = False
        self.port = 0
        self.open()

    def open(self) -> None:
        self._stalled = False
        if self._listener is not None:
            return
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", self.port))
        listener.listen(64)
        self.port = listener.getsockname()[1]
        self._listener = listener
        threading.Thread(target=self._accept, args=(listener,), daemon=True).start()

    def close(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            # A blocked accept returns only on shutdown; close alone leaves it waiting.
            with contextlib.suppress(OSError):
                listener.shutdown(socket.SHUT_RDWR)
            listener.close()
        with self._lock:
            held, self._open = self._open, []
        for sock in held:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()

    def stall(self) -> None:
        self._stalled = True

    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            with self._lock:
                self._open.append(client)
            if self._stalled:
                continue
            try:
                upstream = socket.create_connection(self._target, timeout=10)
            except OSError:
                client.close()
                continue
            with self._lock:
                self._open.append(upstream)
            for source, sink in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(source, sink), daemon=True).start()

    @staticmethod
    def _pump(source: socket.socket, sink: socket.socket) -> None:
        try:
            while data := source.recv(65536):
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (source, sink):
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)


class CheckedSource:
    """The test's ClickHouse as a source: a database `analytics_<suffix>` with a table
    `events (user_id UInt64, ts DateTime, kind String)` and an account that may select
    from that table and holds no grant on `system.query_log`, behind a relay. `drop`
    removes both by their exact names."""

    def __init__(self, ch_client: Any) -> None:
        suffix = uuid.uuid4().hex[:8]
        self.ch = ch_client
        self.database = f"analytics_{suffix}"
        self.account = f"analytics_reader_{suffix}"
        self.password = uuid.uuid4().hex
        target = ch_target()
        self.relay = Relay(str(target["host"]), int(target["port"]))
        ch_client.command(f"CREATE DATABASE {self.database}")
        ch_client.command(
            f"CREATE TABLE {self.database}.events (user_id UInt64, ts DateTime, kind String) "
            "ENGINE = MergeTree ORDER BY ts"
        )
        ch_client.command(
            f"CREATE USER {self.account} IDENTIFIED BY '{self.password}' SETTINGS readonly = 2"
        )
        self.grant()

    def grant(self) -> None:
        self.ch.command(f"GRANT SELECT ON {self.database}.events TO {self.account}")

    def revoke(self) -> None:
        self.ch.command(f"REVOKE SELECT ON {self.database}.events FROM {self.account}")

    def rotate(self) -> None:
        """A new password for the account: the registration is added again with it."""
        self.password = uuid.uuid4().hex
        self.ch.command(f"ALTER USER {self.account} IDENTIFIED BY '{self.password}'")

    def registration(self, name: str = "warehouse") -> dict[str, Any]:
        """The body of a knowledge.query_history.add for schema checks only, through
        the relay."""
        return {
            "name": name,
            "host": "127.0.0.1",
            "port": self.relay.port,
            "secure": False,
            "user": self.account,
            "password": self.password,
            "databases": [self.database],
            "query_log": False,
        }

    def column(self, name: str = "user_id", type: str = "UInt") -> dict[str, str]:
        return {"database": self.database, "table": "events", "column": name, "type": type}

    def statements(self) -> list[str]:
        """Every statement the account ran on the source, oldest first."""
        self.ch.command("SYSTEM FLUSH LOGS query_log")
        rows = self.ch.query(
            "SELECT query FROM system.query_log WHERE user = {user:String} "
            "AND type = 'QueryFinish' AND event_date >= yesterday() "
            "ORDER BY event_time_microseconds",
            parameters={"user": self.account},
        ).result_rows
        return [str(query).strip() for (query,) in rows]

    def drop(self) -> None:
        self.relay.close()
        self.ch.command(f"DROP USER IF EXISTS {self.account}")
        self.ch.command(f"DROP DATABASE IF EXISTS {self.database} SYNC")


class MeasuredSource:
    """The test's ClickHouse as the source of a measurement: a database
    `measured_<suffix>` whose tables and views the test names, and one read-only
    account for each case. Every account holds `SELECT` on `unrelated`, a table no case
    measures, so an account with no grant on a measured table still registers. `drop`
    removes the accounts, the roles and the database by their exact names."""

    def __init__(self, ch_client: Any) -> None:
        self._suffix = uuid.uuid4().hex[:8]
        self.ch = ch_client
        self.database = f"measured_{self._suffix}"
        self._accounts: dict[str, tuple[str, str]] = {}
        self._roles: set[str] = set()
        ch_client.command(f"CREATE DATABASE {self.database}")
        self.table("unrelated", "x UInt8")

    def table(self, name: str, columns: str) -> None:
        self.ch.command(
            f"CREATE TABLE {self.database}.{name} ({columns}) ENGINE = MergeTree ORDER BY tuple()"
        )

    def view(self, name: str, select: str) -> None:
        self.ch.command(f"CREATE VIEW {self.database}.{name} AS {select}")

    def account(self, case: str, *statements: str) -> None:
        """A read-only account for `case`, then each of `statements` as `alter` runs
        them."""
        name, password = f"measured_{case}_{self._suffix}", uuid.uuid4().hex
        self._accounts[case] = (name, password)
        self.ch.command(f"CREATE USER {name} IDENTIFIED BY '{password}' SETTINGS readonly = 2")
        self.alter(case, "GRANT SELECT ON {db}.unrelated TO {account}", *statements)

    def alter(self, case: str, *statements: str) -> None:
        """Run each statement with `{db}` as the database, `{account}` as the case's
        account and `{role}` as the case's role, which exists once a statement creates
        it."""
        role = f"measured_role_{case}_{self._suffix}"
        for statement in statements:
            if "{role}" in statement:
                self._roles.add(role)
            self.ch.command(
                statement.format(db=self.database, account=self._accounts[case][0], role=role)
            )

    def ask(self, case: str, sql: str) -> list[tuple[Any, ...]]:
        """The rows `sql` answers the case's account in a session of its own, with
        `{db}` as the database."""
        name, password = self._accounts[case]
        client = ch_client_from_env(username=name, password=password, database=self.database)
        try:
            return list(client.query(sql.format(db=self.database)).result_rows)
        finally:
            client.close()

    def can_select(self, case: str, table: str, columns: Sequence[str]) -> bool:
        """Whether the account's own `SELECT <columns> FROM <table> LIMIT 0` succeeds.
        False only when ClickHouse answers access denied: any other error is raised, so
        a broken fixture is not read as a refused grant."""
        try:
            self.ask(case, f"SELECT {', '.join(columns)} FROM {{db}}.{table} LIMIT 0")
        except DatabaseError as e:
            if error_code(e) != ACCESS_DENIED:
                raise
            return False
        return True

    def registration(self, case: str) -> dict[str, Any]:
        """The body of a knowledge.query_history.add for schema checks only, named
        after the case, straight to the test's ClickHouse."""
        target = ch_target()
        name, password = self._accounts[case]
        return {
            "name": case,
            "host": target["host"],
            "port": target["port"],
            "secure": target["secure"],
            "user": name,
            "password": password,
            "databases": [self.database],
            "query_log": False,
        }

    def drop(self) -> None:
        for name, _ in self._accounts.values():
            self.ch.command(f"DROP USER IF EXISTS {name}")
        for role in sorted(self._roles):
            self.ch.command(f"DROP ROLE IF EXISTS {role}")
        self.ch.command(f"DROP DATABASE IF EXISTS {self.database} SYNC")
