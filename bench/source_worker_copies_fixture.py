"""The bundled source worker and two owned synthetic MCP upstreams for
`bench/source_worker_copies.py`.

Runs in the source worker's own environment (its wheel and lock), not Loom's:

    python -I bench/source_worker_copies_fixture.py prepare --dir DIR --org ORG --collections 4
    python -I bench/source_worker_copies_fixture.py prepare --dir DIR --org ORG --orgs 3
    python -I bench/source_worker_copies_fixture.py serve --dir DIR

`prepare` writes synthetic keys and certificates under one fixture CA, the worker's
configuration with two profiles (one read with `resources/read`, which lists its
resources in two pages and advertises resource subscriptions; one read through a mapped
`read_document` tool, which a mapped `search_documents` tool searches), a Loom routes
file for that worker, one synthetic
account per org, collection and profile, and `harness.json`, the driver's inputs (no
credential in it).
With `--orgs N` the one worker serves N orgs (`org_names`): each profile permits all of
them, the routes file provisions both profiles for each, and the worker's
`concurrent_per_org` limits each org's reads apart from the others'.

`serve` runs, in one process until SIGTERM:

- the worker's own read and enrollment service (`loom_source_worker.http_service`) over an
  mTLS listener on `localhost`, standing in for the TLS proxy in front of its Unix socket;
- an in-memory credential store with the synthetic accounts in place of the KV backend,
  each lookup delayed by `--credential-latency-ms`;
- the two upstreams, official MCP SDK servers over TLS, each read delayed by
  `--upstream-latency-ms`. Their hosts are `.invalid` names the worker pins to loopback,
  and the fixture CA is added to the worker's public roots in this process only;
- a plain loopback stats endpoint, `GET /stats`, which answers the worker's request counts
  by route and HTTP status and their durations since the last call, then starts afresh.

Per-resource faults come from `faults.json` in the fixture directory. The driver writes it
after the first pass at whose end every faulted resource holds a stored copy, and the
metrics document's `run.faults_on_after_pass` names that pass; until then no file exists
and every resource answers normally, so setup's proof and the first copies succeed:
`{"<resource id>": "denied" | "unsupported" | "timeout" | "unavailable" | "slow"}`.
`denied` answers the read itself with HTTP 403 (the upstream's access refusal),
`unavailable` with 503, `timeout` stalls past the worker's read deadline, `slow` adds
`--slow-ms`, and `unsupported` returns an empty document. The key
`urn:capacity:listing:<connection id>` names every listing and search of one account
instead of a resource, and `urn:capacity:opening:<connection id>` the request that opens
each of its sessions, which is all a capability read waits on. The file is read again
when it changes.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import signal
import ssl
import time
from collections.abc import Iterator
from contextlib import AsyncExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import certifi
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
    load_pem_public_key,
)
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from loom_source_worker import mcp_client
from loom_source_worker.credential_store import CredentialRecord
from loom_source_worker.direct_backend import DirectBackend
from loom_source_worker.enrollment import EnrollmentService
from loom_source_worker.http_service import create_app
from loom_source_worker.main import _parse_settings
from loom_source_worker.protocol import ConnectionBinding
from loom_source_worker.read_service import ReadFailure, ReadService
from mcp import types
from mcp.server import NotificationOptions, Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import AnyUrl, SecretStr
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

ISSUER = "urn:loom:capacity"
HOSTS = {"resource": "resource-upstream.invalid", "mapped": "mapped-upstream.invalid"}
KINDS = ("resource", "mapped")
FAULTS = ("denied", "unsupported", "timeout", "unavailable", "slow")
# Fewer upstream bytes than the default, so the worker admits up to 16 concurrent reads.
MAX_WIRE_BYTES = 1_000_000


def _schema(*names: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {name: {"type": "string"} for name in names},
        "required": list(names),
        "additionalProperties": False,
    }


INPUT_SCHEMA = _schema("id")
OUTPUT_SCHEMA = _schema("id", "title", "uri", "text")
SEARCH_INPUT_SCHEMA = _schema("query")
SEARCH_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": _schema("id", "title")}},
    "required": ["items"],
    "additionalProperties": False,
}
# What every account lists or finds: the resources of the driver's first source of the
# kind (`resource_id(kind, 0, n)`), the resource upstream in pages of `LIST_PAGE`.
LISTED = 5
LIST_PAGE = 3
# The faults file's key for an account's listings and searches, which read no one
# resource, before the account's connection id.
LISTING = "urn:capacity:listing"
# The faults file's key for the request that opens a session of one account.
OPENING = "urn:capacity:opening"


def listed_ids(kind: str) -> list[str]:
    return [f"urn:capacity:{kind}:s00000:r{n:04d}" for n in range(LISTED)]


def title_of(resource_id: str) -> str:
    """The synthetic title a listing or a search shows for one resource."""
    return f"Capacity document {resource_id.rsplit(':', 1)[-1]}"


def text_of(resource_id: str) -> str:
    """The synthetic document text for one resource: fixed, so a refresh changes nothing."""
    return f"Synthetic capacity document {resource_id}. Owned fixture text, no real data."


# --- prepare -------------------------------------------------------------------------


def _write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as out:
        out.write(data)


def _private_pem(key: ec.EllipticCurvePrivateKey | Ed25519PrivateKey) -> bytes:
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())


def _certificate(
    ca: tuple[ec.EllipticCurvePrivateKey, x509.Certificate] | None,
    name: str,
    *,
    sans: tuple[str, ...] = (),
    purpose: x509.ObjectIdentifier | None = None,
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    signer, issuer = (key, subject) if ca is None else (ca[0], ca[1].subject)
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=12))
        .add_extension(x509.BasicConstraints(ca=ca is None, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=ca is not None,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=ca is None,
                crl_sign=ca is None,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
    )
    if ca is not None:
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca[0].public_key()), critical=False
        )
    if purpose is not None:
        builder = builder.add_extension(x509.ExtendedKeyUsage([purpose]), critical=False)
    if sans:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(s) for s in sans]), critical=False
        )
    return key, builder.sign(signer, hashes.SHA256())


def org_names(org: str, orgs: int) -> list[str]:
    """The orgs one fixture serves: `org` itself first, so one org is named as given."""
    return [org, *(f"{org}-{k:02d}" for k in range(1, orgs))]


def owner_name(org_index: int, collection: int) -> str:
    """A collection's owner, distinct across orgs, as the contact address the driver
    derives from it must be: sign-in looks a contact address up in every org."""
    suffix = f"-{org_index:02d}" if org_index else ""
    return f"capacity-owner-{collection:03d}{suffix}"


def _profile(orgs: list[str], kind: str, port: int) -> dict[str, Any]:
    endpoint = f"https://{HOSTS[kind]}:{port}/mcp"
    config: dict[str, Any] = {
        "endpoint": endpoint,
        "bearer_audience": endpoint,
        "limits": {"max_wire_bytes": MAX_WIRE_BYTES},
    }
    if kind == "mapped":
        config["read"] = {
            "name": "read_document",
            "argument_name": "id",
            "input_schema": INPUT_SCHEMA,
            "output_schema": OUTPUT_SCHEMA,
        }
        # No cursor: a search answers one page, which is never complete.
        config["search"] = {
            "name": "search_documents",
            "argument_name": "query",
            "input_schema": SEARCH_INPUT_SCHEMA,
            "output_schema": SEARCH_OUTPUT_SCHEMA,
            "items_path": ["items"],
        }
    return {"organizations": orgs, "config": config}


def prepare(args: argparse.Namespace) -> None:
    root = Path(args.dir)
    root.mkdir(parents=True, exist_ok=False)
    loom, worker = root / "loom", root / "worker"
    ca = _certificate(None, "Source worker capacity fixture root")
    ca_pem = ca[1].public_bytes(Encoding.PEM)
    listener = _certificate(
        ca, "localhost", sans=("localhost",), purpose=ExtendedKeyUsageOID.SERVER_AUTH
    )
    upstream = _certificate(
        ca, HOSTS["resource"], sans=tuple(HOSTS.values()), purpose=ExtendedKeyUsageOID.SERVER_AUTH
    )
    client = _certificate(ca, "loom-capacity-client", purpose=ExtendedKeyUsageOID.CLIENT_AUTH)
    grant_key, enrollment_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    public = PublicFormat.SubjectPublicKeyInfo

    _write(loom / "worker-ca.pem", ca_pem, 0o644)
    _write(loom / "client.pem", client[1].public_bytes(Encoding.PEM), 0o644)
    _write(loom / "client-key.pem", _private_pem(client[0]))
    _write(loom / "grant-key.pem", _private_pem(grant_key))
    _write(
        loom / "enrollment-verifier.pem",
        enrollment_key.public_key().public_bytes(Encoding.PEM, public),
        0o644,
    )
    _write(worker / "ca.pem", ca_pem, 0o644)
    for name, (key, cert) in (("listener", listener), ("upstream", upstream)):
        _write(worker / f"{name}.pem", cert.public_bytes(Encoding.PEM), 0o644)
        _write(worker / f"{name}-key.pem", _private_pem(key))
    _write(worker / "grant-verifier.pem", grant_key.public_key().public_bytes(Encoding.PEM, public))
    _write(worker / "enrollment-key.pem", _private_pem(enrollment_key))

    worker_id = str(uuid4())
    orgs = org_names(args.org, args.orgs)
    ports = {"resource": args.resource_port, "mapped": args.mapped_port}
    settings = {
        "transport": "tls_proxy_unix",
        "worker_id": worker_id,
        "issuer": ISSUER,
        # Never contacted: `serve` reads the accounts from memory instead.
        "vault": {"origin": "https://credentials.invalid", "mount": "capacity"},
        "read_limits": {
            "concurrent": args.concurrent,
            "concurrent_per_org": args.concurrent_per_org,
            "timeout_seconds": args.read_timeout_seconds,
            "content_bytes": 100_000,
        },
        "enrollment": True,
        "profiles": [_profile(orgs, kind, ports[kind]) for kind in KINDS],
    }
    raw = json.dumps(settings).encode()
    digests = dict(zip(KINDS, (p.digest for p in _parse_settings(raw).profiles), strict=True))
    _write(worker / "config.json", raw)

    routes = {
        "version": 1,
        "workers": [
            {
                "worker_id": worker_id,
                "origin": f"https://localhost:{args.worker_port}",
                "issuer": ISSUER,
                "trust_ca_file": "worker-ca.pem",
                "client_certificate_file": "client.pem",
                "client_key_file": "client-key.pem",
                "grant_key_file": "grant-key.pem",
                "enrollment_verifier_file": "enrollment-verifier.pem",
                # The same two profiles for each org the worker serves.
                "profiles": {
                    org: [
                        {"digest": digests[kind], "modes": ["live", "snapshot", "selected_refresh"]}
                        for kind in KINDS
                    ]
                    for org in orgs
                },
                "max_live_requests": 8,
            }
        ],
    }
    _write(loom / "routes.json", json.dumps(routes, indent=2).encode(), 0o644)

    accounts = [
        {
            "org": org,
            "collection": index,
            "owner": owner_name(k, index),
            "kind": kind,
            "connection_id": str(uuid4()),
        }
        for k, org in enumerate(orgs)
        for index in range(args.collections)
        for kind in KINDS
    ]
    _write(worker / "accounts.json", json.dumps(accounts).encode())
    harness = {
        "orgs": orgs,
        "worker_id": worker_id,
        "profiles": digests,
        "accounts": accounts,
        "collections": args.collections,
        "routes_file": str((loom / "routes.json").resolve()),
        "stats_url": f"http://127.0.0.1:{args.stats_port}/stats",
        "faults_file": str((root / "faults.json").resolve()),
        "read_timeout_seconds": args.read_timeout_seconds,
        "worker": {
            "concurrent": args.concurrent,
            "concurrent_per_org": args.concurrent_per_org,
            "ports": {"worker": args.worker_port, **ports, "stats": args.stats_port},
        },
    }
    _write(root / "harness.json", json.dumps(harness, indent=2).encode(), 0o644)
    print(json.dumps({"worker_id": worker_id, "profiles": digests}))


# --- serve ---------------------------------------------------------------------------


class _Accounts:
    """The synthetic accounts, read as the KV backend's records would be."""

    def __init__(self, records: dict[UUID, CredentialRecord], latency_s: float) -> None:
        self._records = records
        self._latency = latency_s

    async def get(self, connection_id: UUID) -> CredentialRecord:
        if self._latency:
            await asyncio.sleep(self._latency)
        record = self._records.get(connection_id)
        if record is None:
            raise ReadFailure("reconnect")
        return record


def _records(
    root: Path, worker_id: UUID, digests: dict[str, str], ports: dict[str, int]
) -> dict[UUID, CredentialRecord]:
    records = {}
    for account in json.loads((root / "worker/accounts.json").read_text()):
        connection = UUID(account["connection_id"])
        kind = account["kind"]
        records[connection] = CredentialRecord(
            binding=ConnectionBinding(
                worker_id=worker_id,
                org=account["org"],
                owner=account["owner"],
                connection_id=connection,
                generation=1,
                profile_digest=digests[kind],
            ),
            state="active",
            auth="bearer",
            audience=f"https://{HOSTS[kind]}:{ports[kind]}/mcp",
            token=SecretStr(f"capacity-{connection}"),
            expires_at=int(time.time()) + 86_400,
        )
    return records


class _Faults:
    """`faults.json`, read again whenever its modification time changes."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stamp: int | None = None
        self._faults: dict[str, str] = {}

    def of(self, resource_id: str) -> str:
        try:
            stamp = self._path.stat().st_mtime_ns
        except FileNotFoundError:
            return ""
        if stamp != self._stamp:
            loaded = json.loads(self._path.read_text())
            if not isinstance(loaded, dict) or not set(loaded.values()) <= set(FAULTS):
                raise ValueError("invalid faults file")
            self._faults, self._stamp = loaded, stamp
        return self._faults.get(resource_id, "")


class _Stats:
    def __init__(self) -> None:
        self.counts: dict[str, dict[str, int]] = {}
        self.samples: dict[str, list[float]] = {}

    def record(self, route: str, status: int, seconds: float) -> None:
        by_status = self.counts.setdefault(route, {})
        by_status[str(status)] = by_status.get(str(status), 0) + 1
        self.samples.setdefault(route, []).append(round(seconds * 1000, 3))

    def drain(self) -> dict[str, Any]:
        """What arrived since the last read; each read starts afresh."""
        counts, self.counts = self.counts, {}
        samples, self.samples = self.samples, {}
        return {"counts": counts, "duration_ms": samples}


def _measured(app: ASGIApp, stats: _Stats) -> ASGIApp:
    async def measured(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        started, status = time.monotonic(), 0

        async def observe(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await app(scope, receive, observe)
        finally:
            stats.record(scope["path"], status, time.monotonic() - started)

    return measured


class _Subscribable(Server[Any, Any]):
    """An SDK server that advertises resource subscriptions, which the SDK's own never
    does."""

    def get_capabilities(
        self,
        notification_options: NotificationOptions,
        experimental_capabilities: dict[str, dict[str, Any]],
    ) -> types.ServerCapabilities:
        capabilities = super().get_capabilities(notification_options, experimental_capabilities)
        if capabilities.resources is not None:
            capabilities.resources.subscribe = True
        return capabilities


def _sdk_server(kind: str, faults: _Faults) -> StreamableHTTPSessionManager:
    sdk: Server[Any, Any] = (_Subscribable if kind == "resource" else Server)(f"capacity-{kind}")

    def text(resource_id: str) -> str:
        # An empty document: the worker answers `unsupported`.
        return "" if faults.of(resource_id) == "unsupported" else text_of(resource_id)

    if kind == "resource":
        # The SDK announces the resources capability only with a list handler, and the
        # worker reads no resource from a server that does not announce it.

        @sdk.list_resources()
        async def list_resources(request: types.ListResourcesRequest) -> types.ListResourcesResult:
            # The cursor is the next row's index; any other text is refused by `int`.
            cursor = request.params.cursor if request.params is not None else None
            ids, start = listed_ids(kind), int(cursor or 0)
            end = start + LIST_PAGE
            return types.ListResourcesResult(
                resources=[
                    types.Resource(uri=AnyUrl(found), name=title_of(found))
                    for found in ids[start:end]
                ],
                nextCursor=str(end) if end < len(ids) else None,
            )

        @sdk.read_resource()
        async def read_resource(uri: AnyUrl) -> str:
            return text(str(uri))

    else:

        @sdk.list_tools()
        async def list_tools() -> list[types.Tool]:
            return [
                types.Tool(
                    name="read_document", inputSchema=INPUT_SCHEMA, outputSchema=OUTPUT_SCHEMA
                ),
                types.Tool(
                    name="search_documents",
                    inputSchema=SEARCH_INPUT_SCHEMA,
                    outputSchema=SEARCH_OUTPUT_SCHEMA,
                ),
            ]

        @sdk.call_tool()
        async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if name == "search_documents":
                # The listed resources whose title holds the query, whatever its case.
                query = str(arguments["query"]).lower()
                found = [(each, title_of(each)) for each in listed_ids(kind)]
                return {
                    "items": [
                        {"id": each, "title": title}
                        for each, title in found
                        if query in title.lower()
                    ]
                }
            resource_id = str(arguments["id"])
            return {
                "id": resource_id,
                "title": resource_id,
                "uri": resource_id,
                "text": text(resource_id),
            }

    return StreamableHTTPSessionManager(app=sdk, json_response=kind == "mapped", stateless=False)


def _read_target(kind: str, body: bytes) -> str | None:
    """The resource a JSON-RPC request reads, `LISTING` for a listing or a search,
    `OPENING` for the request that opens a session, or None for any other request."""
    try:
        message = json.loads(body)
    except ValueError:
        return None
    if not isinstance(message, dict):
        return None
    if message.get("method") == "initialize":
        return OPENING
    # A first page may carry no params.
    if kind == "resource" and message.get("method") == "resources/list":
        return LISTING
    if not isinstance(message.get("params"), dict):
        return None
    params = message["params"]
    if kind == "resource" and message.get("method") == "resources/read":
        return str(params.get("uri"))
    if kind == "mapped" and message.get("method") == "tools/call":
        if params.get("name") == "search_documents":
            return LISTING
        arguments = params.get("arguments")
        return str(arguments.get("id")) if isinstance(arguments, dict) else None
    return None


def _upstream(
    kind: str,
    manager: StreamableHTTPSessionManager,
    faults: _Faults,
    *,
    latency_s: float,
    slow_s: float,
    stall_s: float,
) -> ASGIApp:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        if not request.headers.get("authorization", "").startswith("Bearer capacity-"):
            await Response(status_code=401)(scope, receive, send)
            return
        body = await request.body() if request.method == "POST" else b""
        target = _read_target(kind, body)
        opening = target == OPENING
        if target in (LISTING, OPENING):
            target += ":" + request.headers["authorization"].removeprefix("Bearer capacity-")
        fault = faults.of(target) if target is not None else ""
        # An opening waits only on its own fault: the latency is a read's.
        if target is not None and (fault or not opening):
            if latency_s:
                await asyncio.sleep(latency_s)
            if fault == "denied":
                await Response(status_code=403)(scope, receive, send)
                return
            if fault == "unavailable":
                await Response(status_code=503)(scope, receive, send)
                return
            if fault in ("slow", "timeout"):
                await asyncio.sleep(slow_s if fault == "slow" else stall_s)
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if request.method != "POST" or replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await manager.handle_request(scope, replay, send)

    return app


@contextmanager
def _trusted_fixture_roots(root: Path) -> Iterator[None]:
    """The worker's outbound client trusts its public roots; add the fixture CA to them."""
    bundle = Path(certifi.where())
    combined = root / "worker/public-and-fixture-roots.pem"
    combined.write_bytes(bundle.read_bytes() + b"\n" + (root / "worker/ca.pem").read_bytes())
    original = ssl.SSLContext.load_verify_locations

    def load(
        context: ssl.SSLContext,
        cafile: str | os.PathLike[str] | None = None,
        capath: str | os.PathLike[str] | None = None,
        cadata: str | bytes | None = None,
    ) -> None:
        if cafile is not None and Path(cafile) == bundle:
            cafile = str(combined)
        original(context, cafile=cafile, capath=capath, cadata=cadata)

    ssl.SSLContext.load_verify_locations = load
    try:
        yield
    finally:
        ssl.SSLContext.load_verify_locations = original


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield  # this process handles SIGTERM itself and stops every listener


def _config(app: ASGIApp, port: int, **tls: Any) -> uvicorn.Config:
    return uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        http="h11",
        ws="none",
        lifespan="off",
        log_config=None,
        access_log=False,
        proxy_headers=False,
        server_header=False,
        timeout_graceful_shutdown=3,
        **tls,
    )


async def serve(args: argparse.Namespace) -> None:
    root = Path(args.dir)
    harness = json.loads((root / "harness.json").read_text())
    settings = _parse_settings((root / "worker/config.json").read_bytes())
    worker = root / "worker"
    verifier = load_pem_public_key((worker / "grant-verifier.pem").read_bytes())
    signer = load_pem_private_key((worker / "enrollment-key.pem").read_bytes(), password=None)
    assert isinstance(signer, Ed25519PrivateKey) and isinstance(verifier, Ed25519PublicKey)
    ports = harness["worker"]["ports"]
    store = _Accounts(
        _records(root, settings.worker_id, harness["profiles"], ports),
        args.credential_latency_ms / 1000,
    )
    backend = DirectBackend(store, settings.profiles)
    service = ReadService(
        worker_id=settings.worker_id,
        issuer=settings.issuer,
        verifier=verifier,
        backend=backend,
        limits=settings.read_limits,
    )
    enrollment = EnrollmentService(
        worker_id=settings.worker_id,
        issuer=settings.issuer,
        verifier=verifier,
        signer=signer,
        backend=backend,
    )
    stats = _Stats()

    async def stats_app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            await JSONResponse(stats.drain())(scope, receive, send)

    pinned = {host: ipaddress.IPv4Address("127.0.0.1") for host in HOSTS.values()}

    async def resolve(host: str) -> ipaddress.IPv4Address | None:
        return pinned.get(host)

    mcp_client.resolve_public_address = resolve
    faults = _Faults(Path(harness["faults_file"]))
    managers = {kind: _sdk_server(kind, faults) for kind in KINDS}
    stall = float(harness["read_timeout_seconds"]) * 2
    tls = {
        "ssl_certfile": str(worker / "upstream.pem"),
        "ssl_keyfile": str(worker / "upstream-key.pem"),
    }
    servers = [
        _Server(
            _config(
                _measured(create_app(service, enrollment), stats),
                ports["worker"],
                ssl_certfile=str(worker / "listener.pem"),
                ssl_keyfile=str(worker / "listener-key.pem"),
                ssl_ca_certs=str(worker / "ca.pem"),
                ssl_cert_reqs=ssl.CERT_REQUIRED,
            )
        ),
        *(
            _Server(
                _config(
                    _upstream(
                        kind,
                        managers[kind],
                        faults,
                        latency_s=args.upstream_latency_ms / 1000,
                        slow_s=args.slow_ms / 1000,
                        stall_s=stall,
                    ),
                    ports[kind],
                    **tls,
                )
            )
            for kind in KINDS
        ),
        _Server(_config(stats_app, ports["stats"])),
    ]
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    with _trusted_fixture_roots(root):
        async with AsyncExitStack() as stack:
            for manager in managers.values():
                await stack.enter_async_context(manager.run())
            tasks = [asyncio.create_task(server.serve()) for server in servers]
            async with asyncio.timeout(30):
                while not all(server.started for server in servers):
                    for task in tasks:
                        if task.done():
                            task.result()
                            raise SystemExit("a fixture listener exited before startup")
                    await asyncio.sleep(0.05)
            (root / "ready").touch()
            print("fixture ready", flush=True)
            await stop.wait()
            for server in servers:
                server.should_exit = True
            await asyncio.gather(*tasks)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare", help="Write the keys, configuration and harness inputs")
    p.add_argument("--dir", required=True, help="A new directory for the fixture files")
    p.add_argument("--org", required=True)
    p.add_argument("--collections", type=int, default=4, help="Collections in each org")
    p.add_argument("--orgs", type=int, default=1, help="Orgs the worker serves, 1 to 16")
    p.add_argument("--concurrent", type=int, default=8, help="worker read_limits.concurrent")
    p.add_argument("--concurrent-per-org", type=int, default=4)
    p.add_argument("--read-timeout-seconds", type=int, default=6)
    p.add_argument("--worker-port", type=int, default=18601)
    p.add_argument("--resource-port", type=int, default=18602)
    p.add_argument("--mapped-port", type=int, default=18603)
    p.add_argument("--stats-port", type=int, default=18604)
    s = sub.add_parser("serve", help="Run the worker, the upstreams and the stats endpoint")
    s.add_argument("--dir", required=True)
    s.add_argument("--upstream-latency-ms", type=float, default=20.0)
    s.add_argument("--credential-latency-ms", type=float, default=2.0)
    s.add_argument("--slow-ms", type=float, default=1500.0)
    args = parser.parse_args()
    if args.command == "prepare":
        if not 1 <= args.collections <= 64:
            parser.error("--collections must be 1 to 64")
        if not 1 <= args.orgs <= 16:
            parser.error("--orgs must be 1 to 16")
        # Setup's selection proof runs two checks at once; the wire budget caps it at 16.
        if not 2 <= args.concurrent_per_org <= args.concurrent <= 16:
            parser.error("need 2 <= --concurrent-per-org <= --concurrent <= 16")
        prepare(args)
    else:
        asyncio.run(serve(args))


if __name__ == "__main__":
    main()
