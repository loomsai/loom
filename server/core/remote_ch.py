"""Read-only ClickHouse connections pinned to a vetted address, and why one failed."""

from typing import Any, Literal

import aiohttp
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.core.schema.preflight import AUTH_FAILED
from server.settings import settings


async def connect(
    host: str,
    *,
    address: str,
    port: int,
    secure: bool,
    database: str,
    user: str,
    password: str,
    client_name: str,
    send_receive_timeout: int,
    query_settings: dict[str, Any] | None = None,
    readonly: int | None = 2,
) -> Any:
    """The one clickhouse-connect client builder for another ClickHouse (a tracker host,
    a query-history source, a live source). With a vetted `address` the client connects
    to it and keeps `host` as the Host header, TLS SNI and the certificate name, so a DNS
    answer that changes after the vet cannot point it elsewhere; with none it connects by
    name. `readonly` is sent with every statement; None sends none, for a user the target
    holds at `readonly = 1`, which refuses a statement that sets it. The default, 2, allows
    SELECT only, no DDL and no writes, but lets a statement set settings: `readonly = 1`
    also refuses the `remoteSecure` table function a tracker host's `version_history` and
    `checks` views are built on ("Cannot execute query in readonly mode")."""
    import clickhouse_connect

    settings_ = dict(query_settings or {})
    if readonly is not None:
        settings_ = {"readonly": readonly, **settings_}
    return await clickhouse_connect.get_async_client(
        host=address or host,
        server_host_name=host if address else None,
        port=int(port),
        username=user,
        password=password,
        database=database,
        secure=bool(secure),
        connect_timeout=settings.tracker_source_connect_timeout_s,
        send_receive_timeout=send_receive_timeout,
        compress=True,
        client_name=client_name,
        settings=settings_,
        # No session: a session runs one statement at a time (373), and the live checklist
        # reads its objects at once on one client.
        autogenerate_session_id=False,
    )


def failure(e: BaseException) -> Literal["auth", "unreachable"] | None:
    """Why another ClickHouse failed a statement: "auth" when it refused the login,
    "unreachable" when no answer came, None for anything else. Read from the driver's
    exception type and ClickHouse's code only: the driver's text names the account and the
    address, and can hold a credential."""
    if isinstance(e, TimeoutError):  # the caller's own deadline on the connection or a read
        return "unreachable"
    if isinstance(e, DatabaseError) and e.code in AUTH_FAILED:
        return "auth"
    # The driver raises OperationalError from its transport's error for an address with no
    # route, a refused or dropped connection, a failed TLS handshake and a timeout. A
    # proxy's status and the server's own states have no such cause.
    if isinstance(e, OperationalError) and isinstance(
        e.__cause__, aiohttp.ClientConnectionError | TimeoutError
    ):
        return "unreachable"
    return None
