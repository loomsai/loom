"""`loom router serve`, `loom router migrate` and `loom router identity check-key`: the
router in front of a deployment's cells, its directory's schema and the email-to-org
index's lookup keys (docs/architecture/cells.md, "The router").

The router reads and writes only its directory (`LOOM_ROUTER_PG_DSN`), never a cell's
stores, so neither command connects to ClickHouse or to a memory authority.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any


def _refusal() -> str:
    """Why the router may not run against this configuration ('' when it may)."""
    from server.settings import settings

    if not settings.router_pg_dsn:
        return "set LOOM_ROUTER_PG_DSN to the directory's Postgres"
    if settings.router_pg_dsn == settings.pg_dsn:
        # `loom router migrate` also refuses a database holding a memory authority.
        return "LOOM_ROUTER_PG_DSN is LOOM_PG_DSN: give the directory a database of its own"
    from server.router.routing import usable_upstream

    for name, value in (
        ("LOOM_ROUTER_UPSTREAM_URL", settings.router_upstream_url),
        ("LOOM_ROUTER_UPSTREAM_PROBE_URL", settings.router_upstream_probe_url),
    ):
        if value and not usable_upstream(value):
            return f"{name} is no http(s)://host[:port] with a valid host and no path"
    from server.core.cell import normalise_host
    from server.router.routing import usable_host

    shared = settings.router_shared_host
    if shared and not usable_host(normalise_host(shared)):
        return "LOOM_ROUTER_SHARED_HOST names no valid host"
    if settings.org_host_suffix and not usable_host(normalise_host(settings.org_host_suffix)):
        return "LOOM_ORG_HOST_SUFFIX names no valid host"
    return ""


async def _covered_host() -> str:
    """Why the org host suffix may not serve beside the shared host and the registered
    hosts ('' when it may): a host under it would shadow an org's host. Registration
    refuses such a host once the suffix is set; this covers hosts registered before."""
    from server.core.cell import normalise_host
    from server.router import directory
    from server.router.routing import covered
    from server.settings import settings

    suffix = normalise_host(settings.org_host_suffix)
    try:
        cells, aliases = await directory.routing()
    except directory.DirectoryUnavailable as e:
        return (
            f"LOOM_ORG_HOST_SUFFIX is set and the directory cannot be read to check it: {e.reason}"
        )
    finally:
        await directory.close()
    hosts = {str(c["host"]) for c in cells} | {host for host, _ in aliases}
    if settings.router_shared_host:
        hosts.add(settings.router_shared_host)
    for host in sorted(hosts):
        if covered(normalise_host(host), suffix):
            return f"LOOM_ORG_HOST_SUFFIX covers {host}"
    return ""


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from server.router.app import build_app
    from server.settings import settings

    if refusal := _refusal():
        print(f"loom router serve: {refusal}", file=sys.stderr)
        return 2
    if settings.org_host_suffix and (refusal := asyncio.run(_covered_host())):
        print(f"loom router serve: {refusal}", file=sys.stderr)
        return 2
    if settings.tls_cert_file:
        # The TLS pair is the web port's; the router would serve plain HTTP beside it.
        print(
            "loom router serve: LOOM_TLS_CERT_FILE is set, but the router serves plain HTTP: "
            "unset it for the router",
            file=sys.stderr,
        )
        return 2
    os.environ.setdefault("LOOM_INSTANCE_LABEL", f"cli:router:{args.port}")
    uvicorn.run(
        build_app(),
        host=args.host,
        port=args.port,
        loop="asyncio",
        # A lookup is limited per client address: the one the trusted proxies report.
        proxy_headers=True,
        forwarded_allow_ips=settings.trusted_proxies,
        log_level=args.log_level,
    )
    return 0


def _cmd_migrate(_args: argparse.Namespace) -> int:
    from server.core.schema import pg_migrate
    from server.router import directory

    if refusal := _refusal():
        print(f"loom router migrate: {refusal}", file=sys.stderr)
        return 2
    try:
        applied = asyncio.run(directory.migrate())
    except (directory.DirectoryUnavailable, pg_migrate.MigrationDrift) as e:
        print(f"loom router migrate: {e}", file=sys.stderr)
        return 2
    print("applied: " + (", ".join(applied) if applied else "none (the directory is current)"))
    return 0


def _cmd_check_key(args: argparse.Namespace) -> int:
    from server.router import directory, identity

    if refusal := _refusal():
        print(f"loom router identity check-key: {refusal}", file=sys.stderr)
        return 2
    keys = identity.keyring()
    if args.key_id not in keys:
        print(f"loom router identity check-key: no key {args.key_id} is set", file=sys.stderr)
        return 2
    if args.key_id == max(keys):
        print(
            f"loom router identity check-key: key {args.key_id} is the newest, which every "
            "row is written under: add a newer key first",
            file=sys.stderr,
        )
        return 2

    async def _count() -> int:
        try:
            return await identity.rows_under(args.key_id)
        finally:
            await directory.close()

    try:
        held = asyncio.run(_count())
    except directory.DirectoryUnavailable as e:
        print(f"loom router identity check-key: {e.reason}", file=sys.stderr)
        return 2
    if held:
        print(
            f"loom router identity check-key: {held} rows are held under key {args.key_id}: "
            "run `loom identity reindex` on every cell, then try again",
            file=sys.stderr,
        )
        return 1
    print(
        f"no row is held under key {args.key_id}: remove it from "
        "LOOM_ROUTER_IDENTITY_LOOKUP_KEYS on every router replica"
    )
    return 0


def _add_router_parser(sub: Any) -> None:
    p = sub.add_parser("router", help="The router in front of a deployment's cells.")
    rsub = p.add_subparsers(dest="router_cmd", required=True)
    serve = rsub.add_parser(
        "serve",
        help="Serve the placement, lookup and operator APIs; route other requests to cells.",
    )
    serve.add_argument("--host", default="127.0.0.1", help="Address to listen on")
    serve.add_argument("--port", type=int, default=7780, help="Port to listen on")
    serve.add_argument("--log-level", default="info", help="uvicorn's log level")
    serve.set_defaults(func=_cmd_serve)
    migrate = rsub.add_parser("migrate", help="Apply the directory's pending migrations.")
    migrate.set_defaults(func=_cmd_migrate)
    identity = rsub.add_parser("identity", help="The email-to-org index's lookup keys.")
    isub = identity.add_subparsers(dest="router_identity_cmd", required=True)
    check = isub.add_parser(
        "check-key",
        help="Check that no row of the email-to-org index is held under a lookup key, so "
        "it can be removed from LOOM_ROUTER_IDENTITY_LOOKUP_KEYS; fails while rows "
        "remain (run `loom identity reindex` on every cell first) and for the newest key.",
    )
    check.add_argument("key_id", type=int, help="the key's id in LOOM_ROUTER_IDENTITY_LOOKUP_KEYS")
    check.set_defaults(func=_cmd_check_key)
