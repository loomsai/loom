"""The router's own answers (docs/architecture/cells.md, "The router"):

- `POST /cells/v1/placements`: a cell places a new org, with its own credential
  (`LOOM_CELL_ROUTER_TOKEN` there, its SHA-256 in the directory) and its configuration
  fingerprint, and gets back the cell and deployment id that hold it;
- `GET /cells/v1/cells/<cell>`: the first cell's state (`attaching`, `serving`), for that
  cell's own credential only, which its processes read until they have read `serving`,
  answered from each replica's read of the row at most once per
  `LOOM_ROUTER_DIRECTORY_CACHE_S` (a failed read answering 503 for that window);
- `GET /cells/v1/cells/<cell>/placement?org=`: the cell an org is placed in, or null, for
  the named cell's own credential, read from the directory with the cell's row, at most
  `LOOM_ROUTER_PLACEMENTS_PER_MINUTE` per cell (429 past it); it places nothing;
- `GET /cells/v1/cells/<cell>/capacity`: fresh placement limits, identity and database
  observation time for the named cell's own credential, with Cache-Control: no-store;
- `/cells/v1/cells/<cell>/orgs/...`: the org directory, for the named cell's own credential
  (`server/router/org_routes.py`);
- `POST /cells/v1/cells/<cell>/identity/...`: the email-to-org index, for the named cell's
  own credential (`server/router/identity_routes.py`);
- `GET /cells/lookup?org=`: which cell, and at which host, an org lives in (unauthenticated,
  rate-limited per client address); a placed org's answer is cached and given while the
  directory cannot be read, and before any cell is registered the lookup answers 503 with
  the code `NO_CELL`;
- `POST /cells/v1/operator/cells/<cell>/limit` and `.../credential`: the operator's changes
  to a cell's row (`loom cell limit`, `loom cell credential`), with the router's operator
  credential;
- `POST /cells/v1/operator/cells/<cell>/place`: `loom cell place` places an org with the
  operator credential, verifying the requested cell's deployment id and fingerprint;
- `POST /cells/v1/operator/cells/<cell>/register`: `loom cell prepare` registers a cell,
  once the probe listener (the first cell's at LOOM_ROUTER_UPSTREAM_PROBE_URL, a later
  cell's at its `probe_url`) answers its deployment id, prepare's nonces and the bucket and
  prefix it stores under;
- `GET /cells/v1/cells/<cell>/administration`: the cell's two public bot identities,
  automation and recovery, for that cell's own credential only, rate-limited per cell
  (a budget `/capacity` shares);
- `GET /cells/v1/operator/cells`: the census `loom cell each` runs over, every registered
  cell's identity, origin, configuration fingerprints and public bot identities, refused
  while any cell is not serving and enforced;
- `GET /cells/v1/operator/cells/<cell>/administration`: that census row for one cell, read
  fresh before each action; `POST` to it records the two public bot identities that
  `loom cell automation` proved, with the claimed generation;
- `GET /cells/v1/operator/cells/<cell>`: the cell's row as attach reads it;
- `POST /cells/v1/operator/cells/<cell>/restore-read`: `loom cell restore` reads bounded,
  audited pages of the cell's permanent placements;
- `POST /cells/v1/operator/cells/<cell>/attach/begin`, `.../attach/place`,
  `.../attach/enforced` and `.../attach/serving`: a cell's attach, in that order (a later
  cell's directory mode is `enforced` from registration);
- `POST /cells/v1/operator/cells/<cell>/configuration`: reserve or narrow the cell's
  configuration after store proof, with the claimed generation and exact observed pair;
- `DELETE /cells/v1/operator/cells/<cell>`: `loom cell remove` removes the row of a cell
  that is `attaching` with no placement;
- `GET /livez` and `GET /readyz` (the directory answers, read at most once a second).

Every refusal of a placement writes nothing. A malformed placement body answers 400; the
directory's refusals answer 503, so the cell's request answers 503 and its retry is safe,
except a new org longer than `cell.ORG_MAX_BYTES`, which answers 400 `ORG_TOO_LONG` and no
retry places. A new org that is another spelling of a placed one answers 503 like the other
refusals, though no retry places it. A credential that names no cell, or not this one,
answers 401. Operator placement refusals answer 409; the other operator routes answer a
cell the directory does not hold 404 with `NO_SUCH_CELL`, so a 404 without it is a router
of an earlier build.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import hmac
import json
import logging
import re
import ssl
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, NamedTuple, Protocol
from urllib.parse import parse_qs
from uuid import UUID

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from server.clients._http import new_client
from server.core import cell as cell_state
from server.core.cell_identity import IDENTITY_BYTES, is_cell_name, is_text
from server.core.cell_probe import PATH as PROBE_PATH
from server.router import cell_admin, directory, fingerprints, org_hosts, routing
from server.router.identity_routes import IdentityRoutes
from server.router.limits import (
    ATTACH_BATCH,
    ATTACH_BEGIN_MAX_BYTES,
    MAX_BODY_BYTES,
    MAX_KEYS,
    Limiter,
)
from server.router.org_routes import OrgRoutes
from server.settings import settings

log = logging.getLogger("loom.router")

# How long a readiness answer stands: a probe every second reads the directory once.
READY_TTL_S = 1.0  # not a setting: the probe's own cadence bounds it


def _refused(
    status: int, reason: str, headers: dict[str, str] | None = None, *, code: str = ""
) -> JSONResponse:
    # A client matches `code`, never the message.
    body = {"error": reason, **({"code": code} if code else {})}
    return JSONResponse(body, status_code=status, headers=headers)


def _bearer(request: Request) -> str:
    return routing.bearer(request.headers.get("authorization", ""))


async def _bounded(request: Request, limit: int = MAX_BODY_BYTES) -> bytes | None:
    """The request body, or None past `limit` bytes (refused without reading it all)."""
    size = request.headers.get("content-length")
    if size is not None and (not size.isdigit() or int(size) > limit):
        return None
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > limit:
            return None
    return raw


def _parsed(raw: bytes | None) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):  # not JSON, or nested past the parser's depth
        return None


async def json_body(request: Request) -> Any:
    return _parsed(await _bounded(request))


def placement_refusal(row: directory.Cell) -> str:
    """Why the cell may not place a new org now ('' when it may). It places while it
    is `serving`, or as the first cell while `attaching` once the directory records
    `enforced` (attach step 3), and is not closed."""
    attached = row.state == "serving" or (
        row.is_first and row.state == "attaching" and row.mode == "enforced"
    )
    if not attached:
        return f"cell {row.cell!r} is not attached yet"
    if row.closed:
        return f"cell {row.cell!r} is closed to new orgs"
    return ""


def fingerprint_matches(row: directory.Cell, posted: Any) -> bool:
    """The calling process's fingerprint agrees with a value of the cell's row."""
    if not isinstance(posted, dict) or not _this_version(posted):
        return False
    fields = posted.get("fields")
    if not isinstance(fields, dict):
        return False
    return _agrees(fields, row.current_fp) or _agrees(fields, row.next_fp)


def _agrees(fields: dict[str, Any], value: Any) -> bool:
    """Every field the row's value or this build names is equal, a missing one at its
    default; a field this build does not know and the caller does not send is a newer
    build's, judged by the cell's own gate."""
    if not isinstance(value, dict) or not _this_version(value):
        return False
    theirs = value.get("fields")
    if not isinstance(theirs, dict):
        return False
    for name in set(theirs) | set(cell_state.DEFAULTS):
        if name not in fields and name not in cell_state.DEFAULTS:
            continue
        default = cell_state.DEFAULTS.get(name)
        got, want = fields.get(name, default), theirs.get(name, default)
        if type(got) is not type(want) or got != want:  # `1` is not `true`
            return False
    return True


def _this_version(value: dict[str, Any]) -> bool:
    # An int, as the cell's own gate reads it: `true` and `1.0` are not version 1.
    version = value.get("v")
    return type(version) is int and version == cell_state.FINGERPRINT_VERSION


class _StateRead(NamedTuple):
    """One directory read of a first cell's row for its state route: the row (None when the
    name is not the first cell), or the refusal of a read that failed, and when it ran."""

    row: directory.Cell | None
    error: str
    read_at: float  # monotonic


class _Placed(NamedTuple):
    cell: str
    host: str
    read_at: float  # monotonic


def _answer(org: str, cell: str, host: str) -> JSONResponse:
    # An org with no placement gets the first cell's answer, the same body as an org
    # placed there. Its timing and outage answers can still tell a recently looked-up
    # placed org (cached) from an unplaced one, so an org name is not a secret.
    return JSONResponse({"org": org, "cell": cell, "host": host})


class Router:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        probe_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._clock = clock
        # Where registration's probe goes: None is the network.
        self._probe_transport = probe_transport
        self.placements = Limiter(settings.router_placements_per_minute, clock=clock)
        self.lookups = Limiter(settings.router_lookups_per_minute, clock=clock)
        # A cell's fresh administration identity and capacity reads, per authenticated cell,
        # share lookup admission's configured budget, with separate counters so they do not
        # consume ordinary lookups. The operator's administration reads, like its other
        # routes, are unlimited.
        self._administration = Limiter(settings.router_lookups_per_minute, clock=clock)
        # A cell's placement reads, per authenticated cell: the same per-minute limit as its
        # placements, counted apart so reads never use up placements.
        self._placement_reads = Limiter(settings.router_placements_per_minute, clock=clock)
        # The cells with a capacity read in flight: one each, never queued.
        self._capacity_reading: set[str] = set()
        # The cells' credential hashes, read from the directory at most once per
        # LOOM_ROUTER_DIRECTORY_CACHE_S: a call with a wrong credential reads nothing.
        # A failed read stands for the window too, so an outage is not read once per call.
        self._credentials: dict[str, tuple[str, ...]] = {}
        self._credentials_error = ""
        self._credentials_at: float | None = None
        self._credentials_gen = 0  # bumped when a change makes the cached hashes old
        self._ready_at: float | None = None
        self._ready = ""
        self._lock = asyncio.Lock()
        self._ready_lock = asyncio.Lock()
        # Placed orgs' (cell, host), read again once LOOM_ROUTER_DIRECTORY_CACHE_S old and
        # answered stale while the directory cannot be read: a placement never changes, so
        # an outage costs only uncached lookups. Bounded: the oldest read is forgotten.
        self._placed: OrderedDict[str, _Placed] = OrderedDict()
        # The routing table, read like the credential hashes: at most once per window,
        # and the last one kept while the directory cannot be read.
        self._table: routing.Table | None = None
        self._table_at: float | None = None
        self._table_gen = 0
        self._table_lock = asyncio.Lock()
        self._refreshing: asyncio.Task[None] | None = None
        # Every placed org's cell, refreshed with the table: org hosts and end-user tokens
        # go by it.
        self._org_hosts = org_hosts.Placements()
        self._http: httpx.AsyncClient | None = None
        # The first cell's row as its state route last read it, per cell name: read again
        # once LOOM_ROUTER_DIRECTORY_CACHE_S old, a failed read answering 503 for its window
        # too, so every process of a cell asking each period costs the directory one read
        # per replica per window.
        self._states: dict[str, _StateRead] = {}
        self._states_lock = asyncio.Lock()

    def forget_credentials(self) -> None:
        self._credentials_gen += 1
        self._credentials_at = None
        self._states.clear()  # the rows they were read with are older than the change

    async def _credential(self, name: str) -> tuple[str, ...]:
        async with self._lock:
            now = self._clock()
            stale = self._credentials_at is None or (
                now - self._credentials_at >= settings.router_directory_cache_s
            )
            if stale:
                gen = self._credentials_gen
                try:
                    self._credentials = await directory.credentials()
                    self._credentials_error = ""
                except directory.DirectoryUnavailable as e:
                    self._credentials, self._credentials_error = {}, e.reason
                # A read that began before a change is not kept for a window.
                self._credentials_at = now if gen == self._credentials_gen else None
            if self._credentials_error:
                raise directory.DirectoryUnavailable(self._credentials_error)
            return self._credentials.get(name, ())

    async def authenticated(self, request: Request, name: str) -> str | JSONResponse:
        """The SHA-256 of the bearer when it is cell `name`'s credential as the router
        caches it, else the refusal: 401, or 503 while the directory cannot be read. A
        wrong credential reads nothing; each route checks the hash against its row too."""
        token = _bearer(request)
        if not token or not is_cell_name(name):
            return _refused(401, "the credential names no cell of this directory")
        try:
            expected = await self._credential(name)
        except directory.DirectoryUnavailable as e:
            return _refused(503, e.reason)
        presented = hashlib.sha256(token.encode()).hexdigest()
        if not directory.holds(presented, expected):
            return _refused(401, "the credential names no cell of this directory")
        return presented

    async def place(self, request: Request) -> JSONResponse:
        if not _bearer(request):
            return _refused(401, "the credential names no cell of this directory")
        body = await json_body(request)
        if not isinstance(body, dict):
            return _refused(400, "a placement is a JSON object: org, cell, fingerprint")
        org, name = cell_state.named_org(body.get("org")), body.get("cell")
        if org is None or not is_cell_name(name):
            return _refused(400, "a placement names an org and a cell")
        presented = await self.authenticated(request, name)
        if isinstance(presented, JSONResponse):
            return presented
        if not self.placements.admit(name):
            wait = str(self.placements.wait_s(name))
            return _refused(
                503, f"cell {name!r} placed too many orgs this minute", {"Retry-After": wait}
            )
        posted = body.get("fingerprint")
        replaced = False

        def refusal(locked: directory.Cell) -> str:
            # Judged on the row as locked for the placement, so a cell closed, limited
            # or updated meanwhile is judged as it is now.
            nonlocal replaced
            if not locked.holds(presented):
                replaced = True
                return f"cell {name!r} has another credential now"
            if reason := placement_refusal(locked):
                return reason
            if not fingerprint_matches(locked, posted):
                return f"the calling process's configuration matches no value of {name!r}"
            return ""

        try:
            winner, deployment_id = await directory.place(org, name, refusal, actor=f"cell:{name}")
        except directory.OrgTooLong as e:
            return _refused(400, e.reason, code="ORG_TOO_LONG")
        except (directory.PlacementRefused, directory.DirectoryUnavailable) as e:
            if replaced:
                # The cached hash is older than the row: read the directory again on
                # the next call, and answer as for any credential the row does not hold.
                self.forget_credentials()
                return _refused(401, "the credential names no cell of this directory")
            return _refused(503, e.reason)
        log.info("placement of %s: %s (asked by %s)", org, winner, name)
        return JSONResponse({"cell": winner, "deployment_id": deployment_id})

    async def operator_place(self, request: Request) -> JSONResponse:
        """Place with the operator credential. The CLI checks its local Postgres mode;
        this route trusts that check and verifies the directory's locked identity."""
        body = await self._operator_body(request, MAX_BODY_BYTES)
        if isinstance(body, JSONResponse):
            return body
        org = cell_state.named_org(body.get("org"))
        deployment_id = _text(body, "deployment_id", needed=True)
        if (
            set(body) != {"org", "deployment_id", "fingerprint"}
            or org is None
            or deployment_id is None
        ):
            return _refused(400, "a placement names org, deployment_id and fingerprint")
        if reason := cell_state.org_name_refusal(org):
            return _refused(400, reason, code="ORG_TOO_LONG")
        name = request.path_params["cell"]

        def verify(locked: directory.Cell) -> str:
            if locked.deployment_id != deployment_id:
                return "the calling process names another deployment id"
            if not fingerprint_matches(locked, body["fingerprint"]):
                return f"the calling process's configuration matches no value of {name!r}"
            return ""

        try:
            winner, deployment = await directory.place(
                org, name, placement_refusal, actor="operator", verify=verify
            )
        except directory.PlacementRefused as e:
            return _refused(409, e.reason)
        except directory.DirectoryUnavailable as e:
            return _refused(503, e.reason, code="BACKEND_UNAVAILABLE")
        return JSONResponse({"org": org, "cell": winner, "deployment_id": deployment})

    async def cell_state(self, request: Request) -> JSONResponse:
        """`GET /cells/v1/cells/<cell>`: the first cell's state, for its own credential
        only, from this replica's last read of the row (`_state_row`). A first cell in
        `recording` records a new org only while this answers `attaching`; any other
        answer counts as unreadable there."""
        name = request.path_params["cell"]
        presented = await self.authenticated(request, name)
        if isinstance(presented, JSONResponse):
            return presented
        read = await self._state_row(name)
        if read.row is not None and not read.row.holds(presented):
            # The cached row predates a rotation the credential cache has seen: read again.
            self.forget_credentials()
            read = await self._state_row(name)
        if read.error:
            return _refused(503, read.error)
        row = read.row
        if row is None:
            return _refused(404, f"cell {name!r} is not the first cell")
        if not row.holds(presented):
            return _refused(401, "the credential names no cell of this directory")
        return JSONResponse({"cell": row.cell, "state": row.state})

    async def placement(self, request: Request) -> JSONResponse:
        """`GET /cells/v1/cells/<cell>/placement?org=`: where the directory places an org,
        or null, for the cell's own credential. A cell asks it for an org its registry has
        no row for, which the placement call would place."""
        name = request.path_params["cell"]
        presented = await self.authenticated(request, name)
        if isinstance(presented, JSONResponse):
            return presented
        org = cell_state.named_org(request.query_params.get("org"))
        if org is None:
            return _refused(400, "a placement read names an org: ?org=")
        if not self._placement_reads.admit(name):
            wait = str(self._placement_reads.wait_s(name))
            return _refused(429, "placement read limit reached", {"Retry-After": wait})
        try:
            found = await directory.placement_read(name, org)
        except directory.DirectoryUnavailable as e:
            return _refused(503, e.reason)
        if found is None or not found.holds(presented):
            self.forget_credentials()
            return _refused(401, "the credential names no cell of this directory")
        return JSONResponse({"org": org, "cell": found.placed})

    async def capacity(self, request: Request) -> JSONResponse:
        """Read only this cell's fresh placement limits with its own credential."""
        headers = {"Cache-Control": "no-store"}
        name = request.path_params["cell"]
        presented = await self.authenticated(request, name)
        if isinstance(presented, JSONResponse):
            presented.headers.update(headers)
            return presented
        # Checked first, so a read refused as in progress spends none of the budget.
        if name in self._capacity_reading:
            return _refused(
                429, "a capacity read is already in progress", {**headers, "Retry-After": "1"}
            )
        # The administration read's per-cell limit, keyed after authentication.
        if not self._administration.admit(name):
            return _refused(
                429,
                "administration read limit reached",
                {**headers, "Retry-After": str(self._administration.wait_s(name))},
            )
        self._capacity_reading.add(name)
        try:
            found = await directory.capacity(name)
        except directory.DirectoryUnavailable as e:
            return _refused(503, e.reason, headers)
        finally:
            self._capacity_reading.discard(name)
        if found is None or not found.holds(presented):
            self.forget_credentials()
            return _refused(401, "the credential names no cell of this directory", headers)
        return JSONResponse(
            {
                "cell": found.cell,
                "deployment_id": found.deployment_id,
                "placed_orgs": found.placed,
                "placements_max": found.placements_max,
                "closed": found.closed,
                "observed_at": found.observed_at.isoformat(),
            },
            headers=headers,
        )

    async def _state_row(self, name: str) -> _StateRead:
        """Cell `name`'s row for its state route, read from the directory at most once per
        LOOM_ROUTER_DIRECTORY_CACHE_S; a failed read stands for its window too, timed from
        when the read ended, so a read slower than the window still serves the requests
        queued behind it."""
        async with self._states_lock:
            read = self._states.get(name)
            if read is None or self._clock() - read.read_at >= settings.router_directory_cache_s:
                gen = self._credentials_gen
                try:
                    row = await directory.first_cell_named(name)
                    read = _StateRead(row, "", self._clock())
                except directory.DirectoryUnavailable as e:
                    read = _StateRead(None, e.reason, self._clock())
                # A read that began before a change is not kept for a window.
                if gen == self._credentials_gen:
                    self._states[name] = read
            return read

    async def lookup(self, request: Request) -> JSONResponse:
        client = request.client.host if request.client else ""
        if not self.lookups.admit(client):
            wait = str(self.lookups.wait_s(client))
            return _refused(429, "too many lookups", {"Retry-After": wait})
        org = cell_state.named_org(request.query_params.get("org"))
        if org is None:
            return _refused(400, "a lookup names an org: ?org=")
        cached = self._placed.get(org)
        now = self._clock()
        if cached is not None and now - cached.read_at < settings.router_directory_cache_s:
            return _answer(org, cached.cell, cached.host)
        if cached is not None:
            # Stamped before the read: lookups arriving while it runs, and after it fails,
            # get the cached answer, so a down directory is read at most once a window.
            self._remember(org, cached.cell, cached.host, now)
        try:
            found = await directory.lookup(org)
            if found is not None:
                self._remember(org, *found, now)
            else:
                first = await directory.first_cell()
                found = (first.cell, first.host) if first else None
        except directory.DirectoryUnavailable as e:
            if cached is None:
                return _refused(503, e.reason, code="BACKEND_UNAVAILABLE")
            return _answer(org, cached.cell, cached.host)
        if found is None:
            return _refused(503, "the directory holds no cell yet", code="NO_CELL")
        return _answer(org, *found)

    def _remember(self, org: str, cell: str, host: str, now: float) -> None:
        self._placed.pop(org, None)
        self._placed[org] = _Placed(cell, host, now)
        while len(self._placed) > MAX_KEYS:
            self._placed.popitem(last=False)

    async def _routing_table(self) -> routing.Table | None:
        """The table, read at most once per window. Once there is one it is answered at
        once and a stale one is read again in the background, so a directory that hangs
        delays no request; a failed read keeps the last table and stands for the window."""
        fresh = self._table_at is not None and (
            self._clock() - self._table_at < settings.router_directory_cache_s
        )
        if fresh:
            return self._table
        if self._table is not None:
            self._refreshing = self._refreshing or asyncio.create_task(self._refresh())
            return self._table
        await self._refresh()
        return self._table

    async def _refresh(self) -> None:
        try:
            async with self._table_lock:
                fresh = self._table_at is not None and (
                    self._clock() - self._table_at < settings.router_directory_cache_s
                )
                if fresh:  # read by the request this one waited behind
                    return
                generation = self._table_gen
                try:
                    cells, aliases = await directory.routing()
                except directory.DirectoryUnavailable as e:
                    log.warning("routing: directory unreadable, keeping the last table: %s", e)
                else:
                    self._table = routing.build(
                        cells,
                        aliases,
                        shared_host=settings.router_shared_host,
                        passthrough=settings.router_upstream_url,
                        org_host_suffix=settings.org_host_suffix,
                    )
                try:
                    await self._org_hosts.refresh(self._clock())
                except directory.DirectoryUnavailable as e:
                    log.warning(
                        "routing: org feed unreadable, keeping the placement set of %s "
                        "seconds ago: %s",
                        self._org_hosts_age(),
                        e,
                    )
                # A registration during the read leaves the table stale: read again.
                # A failed read stands for the window like a fresh one.
                if generation == self._table_gen:
                    self._table_at = self._clock()
        finally:
            self._refreshing = None

    def _org_hosts_age(self) -> float | None:
        """Seconds since the placement set last read the feed's end; None before."""
        if self._org_hosts.loaded_at is None:
            return None
        return round(self._clock() - self._org_hosts.loaded_at, 1)

    async def forward(self, request: Request) -> Response:
        """Rules 1 to 4: every request that is not the router's own goes to one cell,
        forwarded as the client sent it (raw path and query), with the router's own
        `X-Forwarded-*` values, both bodies streamed."""
        table = await self._routing_table()
        if table is None:
            return _refused(503, "the router has not read its directory yet")
        host = request.headers.get("host", "")
        body: bytes | None = None
        revoked = ""
        if request.method == "POST" and routing.reads_revoked(table, host, request.url.path):
            body = await _bounded(request)
            if body is None:
                return _refused(413, "a token revocation is a short form")
            # The last `token`, as the cell's own form reading takes it.
            form = parse_qs(body.decode("latin-1"), keep_blank_values=True)
            revoked = (form.get("token") or [""])[-1]
        decision = routing.decide(
            table,
            host=host,
            path=request.url.path,
            authorization=request.headers.get("authorization", ""),
            revoked=revoked,
            org_cells=self._org_hosts.cells,
            hostless=self._org_hosts.hostless,
        )
        if not decision.upstream:
            # A 401 says how to recover, as a cell's own does (RFC 6750 3).
            challenge = {"WWW-Authenticate": 'Bearer error="invalid_token"'}
            headers = challenge if decision.status == 401 else None
            return _refused(decision.status, decision.reason, headers)
        return await self._proxy(request, decision.upstream, body)

    async def _proxy(self, request: Request, upstream: str, body: bytes | None) -> Response:
        if self._http is None:
            self._http = proxy_client()
        dropped = _HOP_BY_HOP | _FORWARDED | _named_by_connection(request.headers.raw)
        headers = [(k, v) for k, v in request.headers.raw if k.lower() not in dropped]
        # The router's own view of the client, never what the client claims: uvicorn has
        # already resolved a trusted balancer's chain into `request.client`.
        headers += [
            (b"x-forwarded-for", (request.client.host if request.client else "").encode()),
            (b"x-forwarded-proto", request.url.scheme.encode()),
            (b"x-forwarded-host", request.headers.get("host", "").encode()),
        ]
        if body is None and not (
            request.headers.get("content-length") or request.headers.get("transfer-encoding")
        ):
            body = b""  # no body was sent: none is framed (no chunked empty body)
        raw_path: bytes = request.scope.get("raw_path") or request.url.path.encode()
        query: bytes = request.scope.get("query_string") or b""
        try:
            url = httpx.URL(upstream).copy_with(
                raw_path=raw_path + (b"?" + query if query else b"")
            )
        except httpx.InvalidURL:
            return _refused(400, "the request's path is not one the router can forward")
        outbound = self._http.build_request(
            request.method,
            url,
            headers=[(k.decode("latin-1"), v.decode("latin-1")) for k, v in headers],
            content=body if body is not None else request.stream(),
        )
        try:
            answer = await self._http.send(outbound, stream=True)
        except httpx.HTTPError as e:
            log.warning("routing: %s unreachable: %s", upstream, type(e).__name__)
            return _refused(502, "the cell this request goes to could not be reached")
        dropped = _HOP_BY_HOP | _named_by_connection(answer.headers.raw)
        response = StreamingResponse(
            answer.aiter_raw(),
            status_code=answer.status_code,
            background=BackgroundTask(answer.aclose),
        )
        # Every header line as the cell sent it: a second Set-Cookie is not a duplicate.
        response.raw_headers = [(k, v) for k, v in answer.headers.raw if k.lower() not in dropped]
        return response

    async def close(self) -> None:
        if self._refreshing is not None:
            self._refreshing.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._refreshing
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def _operator(self, request: Request) -> JSONResponse | None:
        """The refusal of a call that does not carry the router's operator credential.
        It is 512 bits (`lco_` and 128 hex), so it is not guessed online; refusals are
        not rate-limited, since behind an ingress one stranger's refusals would lock
        out every operator."""
        expected = settings.router_operator_sha256
        if not expected:
            return _refused(
                503,
                "the router has no operator credential (LOOM_ROUTER_OPERATOR_SHA256)",
                code="NO_OPERATOR_CREDENTIAL",
            )
        token = _bearer(request)
        # Only an operator credential (`lco_`, as `loom cell credential new --operator`
        # makes it): a cell's (`lcr_`) never operates, even if its hash were configured here.
        presented = hashlib.sha256(token.encode()).hexdigest()
        if token.startswith("lco_") and hmac.compare_digest(presented, expected):
            return None
        return _refused(401, "the operator credential is not the router's")

    async def set_limit(self, request: Request) -> JSONResponse:
        """`loom cell limit`: `{"closed": bool}` and/or `{"placements_max": int | null}`."""
        if refusal := self._operator(request):
            return refusal
        if refusal := _malformed_cell_refusal(request):
            return refusal
        body = _parsed(await _bounded(request, ATTACH_BEGIN_MAX_BYTES))
        if not isinstance(body, dict):
            return _refused(400, "this call's body is a JSON object")
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        known = {"closed", "placements_max"}
        if not isinstance(body, dict) or not body or set(body) - known:
            return _refused(400, "a limit is a JSON object of closed and/or placements_max")
        closed = body.get("closed", directory.UNSET)
        quota = body.get("placements_max", directory.UNSET)
        if "closed" in body and not isinstance(closed, bool):
            return _refused(400, "closed is true or false")
        # `type(...) is int`: `true` is not a count of 1.
        counted = type(quota) is int and 0 <= quota <= cell_state.PLACEMENTS_MAX
        if quota is not directory.UNSET and quota is not None and not counted:
            return _refused(400, "placements_max is a whole number, 0 or more, or null")
        return await _operator_answer(
            lambda: directory.set_limit(
                request.path_params["cell"], closed=closed, placements_max=quota, expected=expected
            )
        )

    async def rotate_credential(self, request: Request) -> JSONResponse:
        """`loom cell credential`: `{"step": "next", "sha256": ...}`, `{"step": "finish"}`
        or `{"step": "revert"}`."""
        if refusal := self._operator(request):
            return refusal
        if refusal := _malformed_cell_refusal(request):
            return refusal
        body = _parsed(await _bounded(request, ATTACH_BEGIN_MAX_BYTES))
        if not isinstance(body, dict):
            return _refused(400, "this call's body is a JSON object")
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        if not isinstance(body, dict) or set(body) - {"step", "sha256"}:
            return _refused(400, "a rotation is a JSON object of step and sha256")
        step, sha = body.get("step"), body.get("sha256", "")
        if step not in ("next", "finish", "revert") or (step == "next") != ("sha256" in body):
            return _refused(400, "a rotation step is next (with sha256), finish or revert")
        if step == "next" and not (isinstance(sha, str) and cell_state.SHA256.fullmatch(sha)):
            return _refused(400, "sha256 is 64 lowercase hex characters: the credential's hash")
        if step == "next" and _is_operator_hash(sha):
            return _refused(400, _OPERATOR_HASH_REFUSAL)
        response = await _operator_answer(
            lambda: directory.rotate_credential(
                request.path_params["cell"], step, sha, expected=expected
            )
        )
        # This replica reads the hashes again on its next call. A 503 is included: its
        # change may have committed (BACKEND_UNAVAILABLE).
        if response.status_code in (200, 503):
            self.forget_credentials()
        return response

    def _forget_routing(self) -> None:
        self._table_gen += 1
        self._table_at = None

    async def register(self, request: Request) -> JSONResponse:
        """`loom cell prepare`: register the cell once its probe address shows the stores
        prepare wrote its nonces to are the ones the cell serves from. The first cell
        (its host is the shared host) is probed at LOOM_ROUTER_UPSTREAM_PROBE_URL, never an
        address prepare names; a later cell at its own `probe_url`."""
        if refusal := self._operator(request):
            return refusal
        if refusal := _malformed_cell_refusal(request):
            return refusal
        parsed = _registration(request.path_params["cell"], await json_body(request))
        if isinstance(parsed, JSONResponse):
            return parsed
        reg, nonces = parsed
        try:
            if refused := await directory.refusal_before_probe(reg):
                return _refused(409, refused)
        except directory.DirectoryUnavailable as e:
            return _refused(503, e.reason, code="BACKEND_UNAVAILABLE")
        if refusal := await _probe(reg, nonces, self._probe_transport):
            return refusal
        # Both addresses must name the nonce-verified deployment before any insert.
        if reg.upstream_url and (
            refusal := await _upstream_check(
                reg,
                self._probe_transport,
                names=_REGISTERING if reg.is_first else _LATER_REGISTERING,
            )
        ):
            return refusal
        # A failed, cancelled or interrupted commit may still have landed, so every
        # outcome, a refusal included, reads the hashes and routes again.
        try:
            row, written = await directory.register(reg)
        except directory.OperatorRefused as e:
            return _refused(409, e.reason)
        except directory.DirectoryUnavailable as e:
            return _refused(503, e.reason, code="BACKEND_UNAVAILABLE")
        finally:
            self.forget_credentials()
            self._forget_routing()
        return JSONResponse(
            {
                "cell": row.cell,
                "is_first": row.is_first,
                "state": row.state,
                "mode": row.mode,
                "registered": written,
                # A later cell's registered pair; the first cell's is None until attach/begin.
                "current_fp": row.current_fp,
                "next_fp": row.next_fp,
            }
        )

    async def _operator_body(
        self, request: Request, limit: int = ATTACH_BEGIN_MAX_BYTES
    ) -> dict[str, Any] | JSONResponse:
        """The operator call's JSON object, or its refusal: the credential, then the cell's
        name, then the body (413 past `limit`, 400 when it is no JSON object)."""
        if refusal := self._operator(request):
            return refusal
        if refusal := _malformed_cell_refusal(request):
            return refusal
        raw = await _bounded(request, limit)
        if raw is None:
            return _refused(413, f"this call's body is at most {limit} bytes")
        body = _parsed(raw)
        if not isinstance(body, dict):
            return _refused(400, "this call's body is a JSON object")
        return body

    async def administration_identity(self, request: Request) -> JSONResponse:
        """Return only this freshly authenticated cell's two public bot identities."""
        if refusal := _malformed_cell_refusal(request):
            return refusal
        name = request.path_params["cell"]
        token = _bearer(request)
        if not token.startswith("lcr_") or len(token) > 256:
            return _refused(401, "the cell credential is not this cell's")
        # The cached credential check comes first, so a stranger neither reads the
        # directory nor spends the limit of a cell it does not hold.
        presented = await self.authenticated(request, name)
        if isinstance(presented, JSONResponse):
            return presented
        if not self._administration.admit(name):
            return _refused(
                429,
                "administration read limit reached",
                {"Retry-After": str(self._administration.wait_s(name))},
            )
        try:
            answer = await directory.administration_identity(name, presented)
        except cell_admin.Unprovisioned:
            # Not an outage: the cell answers automation_unprovisioned, never a retry.
            return _refused(
                404,
                "this cell has no administration identities; run `loom cell automation`",
                code="ADMINISTRATION_UNPROVISIONED",
            )
        except (directory.DirectoryUnavailable, cell_admin.InvalidAdministration):
            return _refused(503, "cell administration identity is unavailable")
        if answer is None:
            return _refused(401, "the cell credential is not this cell's")
        return JSONResponse(answer)

    async def administration_cells(self, request: Request) -> JSONResponse:
        """The operator's closed, bounded fleet census or fresh exact point read."""
        if refusal := self._operator(request):
            return refusal
        if "cell" in request.path_params:
            if refusal := _malformed_cell_refusal(request):
                return refusal
        try:
            return JSONResponse(
                await directory.administration_cells(request.path_params.get("cell"))
            )
        except directory.NoSuchCell as e:
            return _refused(404, e.reason, code="NO_SUCH_CELL")
        except cell_admin.Unprovisioned as e:
            # Not an outage: no retry passes until `loom cell automation` runs for the cell.
            return JSONResponse(
                {
                    "error": "this cell has no administration identities; "
                    "run `loom cell automation`",
                    "code": "ADMINISTRATION_UNPROVISIONED",
                    "cell": e.cell,
                },
                status_code=404,
            )
        except cell_admin.NotReady as e:
            # Not an outage: no retry passes while the cell is not serving (a later cell
            # never is).
            return JSONResponse(
                {
                    "error": "this cell is not serving and enforced",
                    "code": "CELL_NOT_READY",
                    "cell": e.cell,
                },
                status_code=409,
            )
        except (directory.DirectoryUnavailable, cell_admin.InvalidAdministration):
            return _refused(503, "cell administration census is unavailable")

    async def operator_cell(self, request: Request) -> JSONResponse:
        """`GET /cells/v1/operator/cells/<cell>`: the cell's row as attach reads it (its
        refusals, its done check and its resume)."""
        if refusal := self._operator(request):
            return refusal
        if refusal := _malformed_cell_refusal(request):
            return refusal
        return await _answered(
            lambda: directory.attach_read(request.path_params["cell"], audited=True),
            lambda found: {
                **_attach_answer(found),
                "other": found.other,
                "closed": found.row.closed,
                "placements_max": found.row.placements_max,
            },
        )

    async def set_administration(self, request: Request) -> JSONResponse:
        """Record the operator's two proved public identities with a current claim."""
        body = await self._operator_body(request)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        if set(body) != {"bots"} or not isinstance(body["bots"], list):
            return _refused(400, "administration contains only the two public bots")
        try:
            cell_admin.public_pair(
                json.dumps(body["bots"], ensure_ascii=True, separators=(",", ":"))
            )
        except cell_admin.InvalidAdministration:
            return _refused(
                400, "administration requires distinct automation and recovery public identities"
            )
        return await _answered(
            lambda: directory.set_administration(
                request.path_params["cell"], body["bots"], expected=expected
            ),
            lambda answer: answer,
        )

    async def restore_read(self, request: Request) -> JSONResponse:
        """Read permanent placements for a stopped cell's metadata repair."""
        body = await self._operator_body(request, MAX_BODY_BYTES)
        if isinstance(body, JSONResponse):
            return body
        after, expected = body.get("after"), body.get("expected_sha256")
        deployment = _text(body, "deployment_id", needed=True)
        if (
            set(body) != {"deployment_id", "after", "expected_sha256"}
            or deployment is None
            or (
                after is not None
                and (cell_state.named_org(after) is None or cell_state.org_name_refusal(after))
            )
            or (
                expected is not None
                and (
                    not isinstance(expected, str) or re.fullmatch("[0-9a-f]{64}", expected) is None
                )
            )
        ):
            return _refused(400, "restore-read names deployment_id, after and expected_sha256")
        return await _answered(
            lambda: directory.restore_read(
                request.path_params["cell"], deployment, after, expected
            ),
            lambda value: value,
        )

    async def claim(self, request: Request) -> JSONResponse:
        body = await self._operator_body(request, ATTACH_BEGIN_MAX_BYTES)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body, claim=True)
        if isinstance(expected, JSONResponse):
            return expected
        if body:
            return _refused(400, "a control claim contains only expected")
        return await _answered(
            lambda: directory.claim(request.path_params["cell"], expected), _attach_answer
        )

    async def addresses(self, request: Request) -> JSONResponse:
        if request.method == "GET":
            if refused := self._operator(request) or _malformed_cell_refusal(request):
                return refused
            found = await _read_attaching(request.path_params["cell"])
            if isinstance(found, JSONResponse):
                return found
            return JSONResponse(
                {
                    **_attach_answer(found),
                    "router_upstream_url": routing.cell_address(settings.router_upstream_url) or "",
                    "router_upstream_probe_url": routing.cell_address(
                        settings.router_upstream_probe_url
                    )
                    or "",
                }
            )
        body = await self._operator_body(request, ATTACH_BEGIN_MAX_BYTES)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        if set(body) != {"probe_url", "upstream_url", "nonces"} or not _nonces_shaped(
            body.get("nonces")
        ):
            return _refused(
                400, "address refresh requires probe_url, upstream_url and store nonces"
            )
        probe_text = _text(body, "probe_url", needed=True)
        upstream_text = _text(body, "upstream_url")
        probe_url = routing.cell_address(probe_text) if probe_text is not None else None
        upstream_url = routing.cell_address(upstream_text) if upstream_text else ""
        if not probe_url or upstream_text is None or upstream_url is None:
            return _refused(400, "address refresh requires normalized HTTP(S) host-only addresses")
        found = await _read_attaching(request.path_params["cell"])
        if isinstance(found, JSONResponse):
            return found
        if reason := directory.control_refusal(found, expected):
            return _refused(409, reason)
        proposed = replace(found, probe_url=probe_url, upstream_url=upstream_url)

        def configured() -> bool:
            return not found.row.is_first or (probe_url, upstream_url) == (
                routing.cell_address(settings.router_upstream_probe_url),
                routing.cell_address(settings.router_upstream_url),
            )

        if not configured():
            return _refused(
                409, "proposed addresses differ from this router's configured upstreams"
            )
        if not found.row.is_first and upstream_url != found.upstream_url:
            return _refused(409, "a later cell probe refresh cannot change its upstream address")
        if refused := await _probe(
            proposed, body["nonces"], self._probe_transport, writer="update"
        ):
            return refused
        if found.row.is_first:
            if refused := await _upstream_check(proposed, self._probe_transport):
                return refused
        response = await _answered(
            lambda: directory.update_addresses(
                found.row.cell, probe_url, upstream_url, expected=expected, configured=configured
            ),
            _attach_answer,
        )
        if response.status_code in (200, 503):
            self._forget_routing()
        return response

    async def configuration_placements(self, request: Request) -> JSONResponse:
        body = await self._operator_body(request, ATTACH_BEGIN_MAX_BYTES)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        orgs = body.get("orgs")
        keys_fp = _text(body, "keys_fp", needed=True)
        if (
            set(body) != {"orgs", "keys_fp"}
            or keys_fp is None
            or not isinstance(orgs, list)
            or any(cell_state.named_org(org) is None for org in orgs)
        ):
            return _refused(
                400, "placement proof requires keys_fp and an explicit list of configured org names"
            )
        if any(cell_state.org_name_refusal(org) for org in orgs):
            return _refused(400, "a configured org name is too long", code="ORG_TOO_LONG")
        return await _answered(
            lambda: directory.configuration_placements(
                request.path_params["cell"], orgs, expected=expected, keys_fp=keys_fp
            ),
            lambda held: {"cell": request.path_params["cell"], "orgs": held},
        )

    async def configuration(self, request: Request) -> JSONResponse:
        body = await self._operator_body(request, ATTACH_BEGIN_MAX_BYTES)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        if set(body) != {"action", "target_fp", "keys_fp", "nonces"}:
            return _refused(400, "configuration requires action, target_fp, keys_fp and nonces")
        action, target = body["action"], body["target_fp"]
        keys_fp = _text(body, "keys_fp", needed=True)
        if action not in ("config", "finish", "revert") or not fingerprints.readable(target):
            return _refused(400, "configuration requires a supported action and readable target_fp")
        if keys_fp is None:
            return _refused(400, f"keys_fp is text of 1 to {_TEXT_MAX} characters, no NUL")
        if not _nonces_shaped(body["nonces"]):
            return _refused(400, _NONCES_REFUSAL)
        name = request.path_params["cell"]
        found = await _read_attaching(name)
        if isinstance(found, JSONResponse):
            return found
        if reason := directory.control_refusal(found, expected):
            return _refused(409, reason)
        if refused := await self._stores_check(found, body["nonces"]):
            return refused
        response = await _answered(
            lambda: directory.update_configuration(
                name, target, action, keys_fp=keys_fp, refusal=placement_refusal, expected=expected
            ),
            _attach_answer,
        )
        if response.status_code in (200, 503):
            self._forget_routing()
        return response

    async def attach_begin(self, request: Request) -> JSONResponse:
        """`attach/begin`: once the probe listener echoes attach's nonces from the stores
        the row names and the upstream reports the row's deployment id, write when attach
        began, the fingerprints and the root-secret fingerprint
        (`directory.attach_begin`)."""
        body = await self._operator_body(request, ATTACH_BEGIN_MAX_BYTES)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        name = request.path_params["cell"]
        parsed = _begin(body)
        if isinstance(parsed, JSONResponse):
            return parsed
        begin, nonces = parsed
        found = await _read_attaching(name)
        if isinstance(found, JSONResponse):
            return found
        if reason := directory.control_refusal(found, expected) or directory.begin_refusal(
            found, begin
        ):
            return _refused(409, reason)
        if refusal := await self._stores_check(found, nonces):
            return refusal
        return await _answered(
            lambda: directory.attach_begin(name, begin, expected=expected), _attach_answer
        )

    async def attach_place(self, request: Request) -> JSONResponse:
        """`attach/place {deployment_id, orgs}`: a batch of at most ATTACH_BATCH orgs."""
        body = await self._operator_body(request)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        if (
            len(json.dumps(body, ensure_ascii=True, separators=(",", ":")).encode())
            > MAX_BODY_BYTES
        ):
            return _refused(
                413,
                f"a placement batch without its control envelope is at most {MAX_BODY_BYTES} bytes",
            )
        orgs = body.get("orgs")
        deployment_id = _text(body, "deployment_id", needed=True)
        if (
            set(body) != {"deployment_id", "orgs"}
            or deployment_id is None
            or not isinstance(orgs, list)
            or not 0 < len(orgs) <= ATTACH_BATCH
        ):
            return _refused(
                400, f"a batch is a JSON object of deployment_id and 1 to {ATTACH_BATCH} orgs"
            )
        named = [cell_state.named_org(o) for o in orgs]
        if None in named:
            return _refused(400, "each org of a batch is a name an org can have")
        name = request.path_params["cell"]
        batch = [o for o in named if o is not None]
        return await _answered(
            lambda: directory.attach_place(name, deployment_id, batch, expected=expected),
            lambda counts: {"cell": name, "placed": counts[0], "placed_orgs": counts[1]},
        )

    async def attach_enforced(self, request: Request) -> JSONResponse:
        """`attach/enforced {deployment_id}`: record the directory mode `enforced`."""
        body = await self._operator_body(request)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        deployment_id = _text(body, "deployment_id", needed=True)
        if set(body) != {"deployment_id"} or deployment_id is None:
            return _refused(400, "attach/enforced is a JSON object of deployment_id")
        name = request.path_params["cell"]
        return await _answered(
            lambda: directory.attach_enforced(name, deployment_id, expected=expected),
            _attach_answer,
        )

    async def attach_serving(self, request: Request) -> JSONResponse:
        """`attach/serving {deployment_id, nonces}`: once the probe and the upstream check
        pass again, mark the cell `serving` with the issuers its fingerprints accept;
        a `serving` cell answers 200 at once."""
        body = await self._operator_body(request)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        deployment_id = _text(body, "deployment_id", needed=True)
        nonces: Any = body.get("nonces")
        if set(body) != {"deployment_id", "nonces"} or deployment_id is None:
            return _refused(400, "attach/serving is a JSON object of deployment_id and nonces")
        if not _nonces_shaped(nonces):
            return _refused(400, _NONCES_REFUSAL)
        name = request.path_params["cell"]
        found = await _read_attaching(name)
        if isinstance(found, JSONResponse):
            return found
        if reason := directory.control_refusal(found, expected):
            return _refused(409, reason)
        if not found.served(deployment_id):
            if reason := directory.attach_refusal(found, deployment_id, enforced=True):
                return _refused(409, reason)
            if refusal := await self._stores_check(found, nonces):
                return refusal
        response = await _answered(
            lambda: directory.attach_serving(name, deployment_id, expected=expected), _attach_answer
        )
        # A 503's change may have committed: this replica reads the cell's issuers and state
        # on its next request either way.
        if response.status_code in (200, 503):
            self._forget_routing()
            # Under the lock: a state read in flight stores its row first, then loses it.
            async with self._states_lock:
                self._states.pop(name, None)
        return response

    async def remove(self, request: Request) -> JSONResponse:
        """`DELETE /cells/v1/operator/cells/<cell>` (`loom cell remove`): remove the row of
        a cell `attaching` with no placement (`directory.remove`). The router cannot read
        the cell's Postgres: `loom cell remove` checks that a first cell's reads `open`, and
        a direct call skips that check."""
        body = await self._operator_body(request, ATTACH_BEGIN_MAX_BYTES)
        if isinstance(body, JSONResponse):
            return body
        expected = _control(body)
        if isinstance(expected, JSONResponse):
            return expected
        if body:
            return _refused(400, "a removal contains only expected")
        name = request.path_params["cell"]
        response = await _answered(
            lambda: directory.remove(name, expected=expected),
            lambda row: {"cell": row.cell, "removed": True},
        )
        # A 503 is included: the removal may have committed (BACKEND_UNAVAILABLE).
        if response.status_code in (200, 503):
            self.forget_credentials()
            self._forget_routing()
        return response

    async def _stores_check(
        self, found: directory.Attaching, nonces: dict[str, str | None]
    ) -> JSONResponse | None:
        """The registration probe at the row's `probe_url` and the upstream check at its
        `upstream_url`, outside any directory transaction: the stores attach reads are the
        ones the live cell serves from, and routing reaches that deployment. A bucket nonce
        is named exactly when the row records a bucket: the probe answers a bucket without
        one as null, so a null for a bucketed cell would prove nothing."""
        if (nonces["bucket"] is None) != (not found.bucket):
            return _refused(400, _NONCES_REFUSAL)
        if refusal := await _probe(found, nonces, self._probe_transport, writer="attach"):
            return refusal
        return await _upstream_check(found, self._probe_transport, names=_ATTACHING)

    async def livez(self, _request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def readyz(self, _request: Request) -> JSONResponse:
        async with self._ready_lock:
            now = self._clock()
            if self._ready_at is None or now - self._ready_at >= READY_TTL_S:
                try:
                    await directory.ping()
                    self._ready = ""
                except directory.DirectoryUnavailable as e:
                    self._ready = e.reason
                if not self._ready and self._org_hosts.loaded_at is None:
                    # Not ready until the placement set has loaded: until then every org
                    # host would answer 421, and every end-user token would go to the
                    # first cell. A refresh already running is waited for.
                    await self._routing_table()
                    if self._refreshing is not None:
                        await asyncio.shield(self._refreshing)
                    if self._org_hosts.loaded_at is None:
                        self._ready = "the router has not loaded its placement set yet"
                self._ready_at = now
            reason = self._ready
        if reason:
            return _refused(503, reason)
        # The age only: /readyz answers on every host, an org host included.
        return JSONResponse({"status": "ok", "placement_set": {"age_s": self._org_hosts_age()}})


# Headers that describe one connection, not the message (RFC 9110 7.6.1).
_HOP_BY_HOP = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authorization",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
    }
)
# What a client claims about where it came from: the router writes its own.
_FORWARDED = frozenset(
    {b"x-forwarded-for", b"x-forwarded-proto", b"x-forwarded-host", b"forwarded"}
)
_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def _named_by_connection(raw: list[tuple[bytes, bytes]]) -> frozenset[bytes]:
    """The headers a `Connection` header names, which describe the hop too."""
    return frozenset(
        name.strip().lower()
        for k, v in raw
        if k.lower() == b"connection"
        for name in v.split(b",")
        if name.strip()
    )


async def _own(_request: Request) -> JSONResponse:
    return _refused(405, "the router answers this path with GET only")


# A connect bound so a gone cell answers 502 soon, no read bound (an event stream may
# idle), and no bound on open connections, so a request never waits for a pool slot.
PROXY_TIMEOUT = httpx.Timeout(None, connect=5.0)  # not a setting: cells share the network
PROXY_LIMITS = httpx.Limits(  # not a setting: 100 idle connections kept, not a cap
    max_connections=None, max_keepalive_connections=100
)


def proxy_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """The client the forward uses (PROXY_TIMEOUT, PROXY_LIMITS)."""
    return new_client(transport=transport, timeout=PROXY_TIMEOUT, limits=PROXY_LIMITS)


def _malformed_cell_refusal(request: Request) -> JSONResponse | None:
    """The refusal of a cell name no cell can have, before the directory is asked."""
    if not is_cell_name(request.path_params["cell"]):
        return _refused(404, "no cell has that name", code="NO_SUCH_CELL")
    return None


# A probe answers from memory or reads three keys: a few seconds is ample.
PROBE_TIMEOUT = httpx.Timeout(10.0, connect=5.0)  # not a setting: the probe's shape bounds it
PROBE_DEADLINE_S = 15.0  # not a setting: the whole probe, however slowly it answers
# The longest a registration's answer can take: the read before the probe, the probe and
# the main-port check and write. The client waits at least this long.
REGISTER_ANSWER_MAX_S = (  # not a setting: derived
    directory.REFUSAL_READ_MAX_S + 2 * PROBE_DEADLINE_S + directory.REGISTER_MAX_S
)
_SECONDS = re.compile(r"[0-9]{1,6}")  # ASCII digits: str.isdigit takes any script's
_TEXT_MAX = 1024  # not a setting: a host, an id, a bucket name or prefix is far shorter
_NONCE_MAX = 128  # not a setting: prepare's nonces are 32 hex characters
# The listener echoes the deployment id, bucket and prefix (each at most _TEXT_MAX) and
# three nonces (each at most _NONCE_MAX), 6 bytes a character at most as JSON; the rest
# is room for the keys.
PROBE_ANSWER_MAX = 6 * (3 * _TEXT_MAX + 3 * _NONCE_MAX) + 4096  # not a setting: derived
_NONCES = ("postgres", "clickhouse", "bucket")


def _storable(value: Any) -> bool:
    """Text of at most _TEXT_MAX characters that Postgres can store (no NUL, no lone
    surrogate): malformed otherwise, never a directory outage."""
    if not isinstance(value, str) or len(value) > _TEXT_MAX or "\x00" in value:
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _text(body: dict[str, Any], key: str, *, needed: bool = False) -> str | None:
    value = body.get(key, "")
    if not _storable(value) or (needed and not value):
        return None
    return str(value)


async def _read_attaching(name: str) -> directory.Attaching | JSONResponse:
    """The row `begin` and `serving` judge before their probe, or the answer for an unknown
    cell or an unreachable directory."""
    try:
        return await directory.attach_read(name)
    except directory.NoSuchCell as e:
        return _refused(404, e.reason, code="NO_SUCH_CELL")
    except directory.DirectoryUnavailable as e:
        return _refused(503, e.reason, code="BACKEND_UNAVAILABLE")


def _nonce(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= _NONCE_MAX and value.isascii()


def _nonces_shaped(nonces: Any) -> bool:
    """Prepare's and attach's nonces: postgres, clickhouse and bucket (null when the cell
    has no bucket, which each caller checks against the bucket it knows)."""
    return (
        isinstance(nonces, dict)
        and set(nonces) == set(_NONCES)
        and _nonce(nonces["postgres"])
        and _nonce(nonces["clickhouse"])
        and (nonces["bucket"] is None or _nonce(nonces["bucket"]))
    )


# Cell administration reads the deployment id back, so registration and attach/begin
# refuse one past IDENTITY_BYTES.
_DEPLOYMENT_ID_REFUSAL = (
    f"deployment_id is text of 1 to {IDENTITY_BYTES} UTF-8 bytes, with no control character"
)
_NONCES_REFUSAL = (
    "nonces names postgres, clickhouse and bucket (null with no bucket), each ASCII text of 1 "
    f"to {_NONCE_MAX} characters"
)

# The allow lists `attach/begin` audits: what attach judged the cell's stores by.
_ALLOW_LISTS = (
    "ch_allow_users",
    "ch_allow_user_directories",
    "ch_allow_objects",
    "ch_allow_replicas",
    "pg_allow_roles",
)


def _fingerprint_shaped(value: Any) -> bool:
    """A fingerprint of this version (`v`) with a `fields` object, every value of which
    Postgres's jsonb stores: no NaN or infinity, no lone surrogate, no NUL (malformed, never
    a directory outage)."""
    if not (isinstance(value, dict) and isinstance(value.get("fields"), dict)):
        return False
    if type(value.get("v")) is not int or value["v"] != cell_state.FINGERPRINT_VERSION:
        return False
    try:
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
    except (ValueError, UnicodeEncodeError, RecursionError):
        return False
    return not _holds_nul(value)


def _holds_nul(value: Any) -> bool:
    """Whether a NUL is in any string or key of a decoded JSON value: walked with a stack,
    so a value nested past Python's recursion limit is judged too."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item:
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _begin(body: dict[str, Any]) -> tuple[directory.Begin, dict[str, str | None]] | JSONResponse:
    known = {"deployment_id", "current_fp", "next_fp", "keys_fp", "nonces", *_ALLOW_LISTS}
    if set(body) != known:
        return _refused(400, "attach/begin is a JSON object of " + ", ".join(sorted(known)))
    deployment_id = body["deployment_id"]
    if not is_text(deployment_id, IDENTITY_BYTES):
        return _refused(400, _DEPLOYMENT_ID_REFUSAL)
    keys_fp = _text(body, "keys_fp", needed=True)
    if keys_fp is None:
        return _refused(400, f"keys_fp is text of 1 to {_TEXT_MAX} characters, no NUL")
    current, nxt = body["current_fp"], body["next_fp"]
    if not _fingerprint_shaped(current) or not (nxt is None or _fingerprint_shaped(nxt)):
        return _refused(400, "current_fp is a fingerprint, and next_fp one or null")
    allowed: dict[str, list[str]] = {}
    for key in _ALLOW_LISTS:
        listed = body[key]
        if not isinstance(listed, list) or not all(_storable(i) and i for i in listed):
            return _refused(400, f"{key} is a list of text of 1 to {_TEXT_MAX} characters")
        allowed[key] = list(listed)
    if not _nonces_shaped(body["nonces"]):
        return _refused(400, _NONCES_REFUSAL)
    begin = directory.Begin(
        deployment_id=deployment_id,
        current_fp=current,
        next_fp=nxt,
        keys_fp=keys_fp,
        allowed=allowed,
    )
    return begin, dict(body["nonces"])


_OPERATOR_HASH_REFUSAL = (
    "that is the operator credential's hash: a cell's credential must be its own "
    "(`loom cell credential new`)"
)


def _is_operator_hash(sha: str) -> bool:
    """Whether `sha` is the router's operator credential's: a cell holding it could make
    every operator change."""
    return hmac.compare_digest(sha, settings.router_operator_sha256)


# What only a later cell's registration names; a build that sends none of them predates it.
_LATER_FIELDS = frozenset({"upstream_url", "current_fp", "next_fp", "keys_fp"})


def _registration(
    cell: str, body: Any
) -> tuple[directory.Registration, dict[str, str | None]] | JSONResponse:
    known = {"host", "deployment_id", "credential_sha256", "bucket", "bucket_prefix"}
    if not isinstance(body, dict) or (
        set(body) - known - {"probe_url", "nonces", "held"} - _LATER_FIELDS
    ):
        return _refused(
            400,
            "a registration is a JSON object of " + ", ".join(sorted(known)) + ", held and "
            "nonces, with a later cell's probe_url, upstream_url, current_fp, next_fp and "
            "keys_fp",
        )
    deployment_id = body.get("deployment_id")
    if not is_text(deployment_id, IDENTITY_BYTES):
        return _refused(400, _DEPLOYMENT_ID_REFUSAL)
    host_text = _text(body, "host", needed=True)
    sha = _text(body, "credential_sha256", needed=True)
    bucket, prefix = _text(body, "bucket"), _text(body, "bucket_prefix")
    probe = _text(body, "probe_url")
    if host_text is None or bucket is None or prefix is None or probe is None:
        return _refused(
            400,
            f"host is required, and host, bucket, bucket_prefix and probe_url are text of at "
            f"most {_TEXT_MAX} characters, with no NUL and no lone surrogate",
        )
    host = cell_state.normalise_host(host_text)
    # A host is written once and never moved: the address rule, one spelling.
    if not routing.usable_host(host):
        return _refused(400, "host names no valid host")
    if sha is None or not cell_state.SHA256.fullmatch(sha):
        return _refused(400, "credential_sha256 is 64 lowercase hex characters: the hash")
    if _is_operator_hash(sha):
        return _refused(400, _OPERATOR_HASH_REFUSAL)
    held = body.get("held")
    counts = ("tenancy_rows", "state_rows", "prefix_objects", "processes_without_cell")
    if not (
        isinstance(held, dict)
        and set(held) == set(counts)
        and all(type(held[k]) is int and 0 <= held[k] < 2**31 for k in counts)
    ):
        return _refused(400, "held counts the cell's " + ", ".join(counts))
    nonces: Any = body.get("nonces")
    if not (_nonces_shaped(nonces) and (nonces["bucket"] is None) == (not bucket)):
        return _refused(400, _NONCES_REFUSAL)
    if prefix and not bucket:
        return _refused(400, "a bucket_prefix is named with its bucket")
    if bucket and (not prefix or prefix != prefix.strip("/")):
        # A cell's own settings refuse these (LOOM_DOCUMENT_S3_PREFIX), so no listener
        # could echo them back.
        return _refused(400, "a bucket's prefix is named, with no leading or trailing /")
    probe_address = routing.cell_address(probe) if probe else ""
    if probe_address is None:
        return _refused(400, "probe_url, when given, is http(s)://host[:port] with a valid host")
    # What needs no configuration is judged above; what depends on the first cell, below.
    shared_host = cell_state.normalise_host(settings.router_shared_host)
    if not shared_host:  # unset, or no host it can read (`loom router serve` refuses that)
        return _refused(
            409,
            "the router needs LOOM_ROUTER_SHARED_HOST, a valid host, to tell the first cell "
            "from a later one",
        )
    is_first = host == shared_host
    upstream = ""
    if is_first:
        if probe:
            return _refused(
                400, "the first cell is probed at the router's own address: no probe_url"
            )
        if "upstream_url" in body:
            return _refused(400, "the first cell uses the router's upstream: no upstream_url")
        if "current_fp" in body or "next_fp" in body or "keys_fp" in body:
            return _refused(400, "the first cell registers no fingerprint pair or keys_fp")
        # The router's own configuration, never prepare's: the deployment it fronts.
        address = routing.cell_address(settings.router_upstream_probe_url) or ""
        if not address:
            return _refused(
                409,
                "the router needs LOOM_ROUTER_UPSTREAM_PROBE_URL (http or https with a host) "
                "to register the first cell",
            )
        # The upstream may be '': only a new row copies it (the directory refuses one
        # without it), and a rerun probes and answers without it.
        upstream = routing.cell_address(settings.router_upstream_url) or ""
        keys_fp = ""
    else:
        # Before the upgrade check: an older prepare always sent probe_url.
        if not probe_address:
            return _refused(400, "a later cell names its probe_url")
        if not _LATER_FIELDS & body.keys():
            return _refused(
                400,
                "a later cell's registration needs an upgraded `loom cell prepare`, which "
                "sends " + ", ".join(sorted(_LATER_FIELDS)),
            )
        if not {"current_fp", "next_fp"} <= body.keys():
            return _refused(400, "a later cell names current_fp and next_fp explicitly")
        keys_fp = _text(body, "keys_fp", needed=True) or ""
        if not keys_fp:
            return _refused(400, f"a later cell names keys_fp: text of 1 to {_TEXT_MAX} characters")
        proposed = _text(body, "upstream_url", needed=True)
        upstream = (routing.cell_address(proposed) if proposed else None) or ""
        if not upstream:
            return _refused(400, "a later cell names its main-port upstream_url origin")
        if upstream == probe_address:
            return _refused(400, "the main-port upstream_url must differ from probe_url")
        address = probe_address
    reg = directory.Registration(
        cell=cell,
        host=host,
        deployment_id=deployment_id,
        credential_sha256=sha,
        bucket=bucket,
        bucket_prefix=prefix,
        probe_url=address,
        is_first=is_first,
        upstream_url=upstream,
        current_fp=body.get("current_fp"),
        next_fp=body.get("next_fp"),
        keys_fp=keys_fp,
        tenancy_rows=held["tenancy_rows"],
        state_rows=held["state_rows"],
        prefix_objects=held["prefix_objects"],
        processes_without_cell=held["processes_without_cell"],
    )
    # A first cell's pair fields are refused above; only a later cell records a pair.
    if not is_first and (reason := fingerprints.later_pair_refusal(vars(reg))):
        return _refused(400, reason)
    return reg, dict(nonces)


@functools.cache
def _trusted_cas() -> ssl.SSLContext:
    """The certificate authorities the forward trusts (SSL_CERT_FILE, SSL_CERT_DIR): the
    probe reads no proxy from the environment, but a cell behind a private CA is reached
    as the forward reaches it. Built once: the environment it reads is the process's, and
    reading the bundle again would block the loop on every probe."""
    return httpx.create_ssl_context(trust_env=True)


async def _fetch(
    url: str, transport: httpx.AsyncBaseTransport | None
) -> tuple[int, str, Any] | None:
    """GET `url` within the probe's bounds: its status, Retry-After and JSON answer (None
    when it is no JSON, or past the cap); None when it could not be reached. The whole
    call is bounded, and so is the answer's size: it is asked uncompressed and an encoded
    answer is read as none, so the cap counts what was received."""
    try:
        async with asyncio.timeout(PROBE_DEADLINE_S):
            async with (
                new_client(
                    timeout=PROBE_TIMEOUT,
                    trust_env=False,
                    verify=_trusted_cas(),
                    transport=transport,
                ) as client,
                client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as r,
            ):
                status, retry_after = r.status_code, r.headers.get("retry-after", "")
                # Never inflated: an encoded answer is no listener's, which sends none.
                encoded = r.headers.get("content-encoding", "identity") not in ("", "identity")
                raw = b""
                if not encoded:
                    async for chunk in r.aiter_bytes():
                        raw += chunk
                        if len(raw) > PROBE_ANSWER_MAX:
                            break
    except (httpx.HTTPError, TimeoutError) as e:
        # The error's text goes to the router's log only (a certificate it cannot verify
        # reads as unreachable to the caller): never into an answer.
        log.warning("register: %s unreachable: %s: %s", url, type(e).__name__, e)
        return None
    try:
        answer = json.loads(raw) if not encoded and len(raw) <= PROBE_ANSWER_MAX else None
    except (ValueError, RecursionError):  # nested past the parser's depth
        answer = None
    return status, retry_after, answer


class _Stores(Protocol):
    """What the probe and the upstream check compare: a registration, or a cell's row."""

    @property
    def deployment_id(self) -> str: ...
    @property
    def bucket(self) -> str: ...
    @property
    def bucket_prefix(self) -> str: ...
    @property
    def probe_url(self) -> str: ...
    @property
    def upstream_url(self) -> str: ...


async def _probe(
    reg: _Stores,
    nonces: dict[str, str | None],
    transport: httpx.AsyncBaseTransport | None,
    *,
    writer: str = "prepare",
) -> JSONResponse | None:
    """None when the probe listener at the cell's probe address answers its deployment id,
    the nonces `writer` (prepare, or attach) wrote and the bucket and prefix it names, else
    the refusal. A busy listener answers 503 `PROBE_BUSY` with its Retry-After; an
    unreachable one, or one that cannot read a store, 503 `PROBE_UNREACHABLE`: the caller
    waits and asks again."""
    fetched = await _fetch(reg.probe_url + PROBE_PATH, transport)
    if fetched is None:
        return _refused(503, "the probe address could not be reached", code="PROBE_UNREACHABLE")
    status, retry_after, answer = fetched
    if status == 429:
        # Passed on only as a short count of seconds: the listener's text is not ours.
        # At least 1: a 0 would have prepare ask again at once.
        ok = _SECONDS.fullmatch(retry_after) and int(retry_after) > 0
        retry_after = retry_after if ok else "1"
        return _refused(
            503, "the probe listener is busy", {"Retry-After": retry_after}, code="PROBE_BUSY"
        )
    if status == 503 and isinstance(answer, dict) and answer.get("store") in _NONCES:
        # The listener's own answer names the store it could not read.
        store = answer["store"]
        return _refused(503, f"the probe listener could not read {store}", code="PROBE_UNREACHABLE")
    if status in (502, 503, 504):  # a gateway in front of a listener it could not reach
        return _refused(503, "the probe address could not be reached", code="PROBE_UNREACHABLE")
    if status != 200 or not isinstance(answer, dict):
        return _refused(409, f"the probe address did not answer as a probe listener ({status})")
    if answer.get("deployment_id") != reg.deployment_id:
        return _refused(409, "the probe address reports another deployment id")
    if "nonces" not in answer:
        # The main port answers the same path with the id alone.
        return _refused(
            409,
            "the probe address answered as a main port, not the probe listener "
            "(LOOM_CELL_PROBE_PORT)",
        )
    # Before the nonces: a listener storing elsewhere reads no bucket nonce, and its bucket
    # names what to fix.
    if answer.get("bucket") != {"name": reg.bucket, "prefix": reg.bucket_prefix}:
        return _refused(409, "the probe listener stores under another bucket or prefix")
    if answer.get("nonces") != nonces:
        return _refused(409, f"the probe listener does not read the stores {writer} wrote to")
    return None


# What registration's upstream check names: the router's own settings, which it copies.
_REGISTERING = ("LOOM_ROUTER_UPSTREAM_URL", "LOOM_ROUTER_UPSTREAM_PROBE_URL")
# What a later cell's registration names: the addresses its own request sends.
_LATER_REGISTERING = ("upstream_url", "probe_url")
# What attach's names: the addresses the directory row records.
_ATTACHING = ("the directory row's upstream_url", "its probe_url")


async def _upstream_check(
    reg: _Stores,
    transport: httpx.AsyncBaseTransport | None,
    *,
    names: tuple[str, str] = _REGISTERING,
) -> JSONResponse | None:
    """None when the main port reports the deployment id its probe listener did, else the
    refusal, naming the upstream and probe addresses as `names` does: the row's upstream
    must be the deployment probed. The main port answers the id from memory and sets no
    rate of its own: a 429, 502, 503 or 504 there is a proxy's in front of it, and is asked
    again."""
    upstream, probe = names
    fetched = await _fetch(reg.upstream_url + PROBE_PATH, transport)
    if fetched is None or fetched[0] in (429, 502, 503, 504):
        return _refused(503, f"{upstream} could not be reached", code="PROBE_UNREACHABLE")
    status, _retry_after, answer = fetched
    if status != 200 or not isinstance(answer, dict):
        return _refused(409, f"{upstream} did not answer as Loom ({status})")
    if "nonces" in answer:
        # The probe listener answers the same path with its nonces.
        return _refused(
            409,
            f"{upstream} answered as the probe listener, not the main port",
        )
    if answer.get("deployment_id") == "":
        # A serving process has verified its deployment at boot, so '' never changes: it
        # runs without the Postgres authority, which a cell needs.
        return _refused(
            409,
            f"{upstream} reports no deployment id: it runs without the "
            "Postgres authority (LOOM_STORAGE_AUTHORITY=postgres), which a cell needs",
        )
    if answer.get("deployment_id") != reg.deployment_id:
        return _refused(
            409,
            f"{upstream} reports another deployment id than {probe}: they must name one deployment",
        )
    return None


async def _answered[T](
    call: Callable[[], Awaitable[T]], render: Callable[[T], dict[str, Any]]
) -> JSONResponse:
    """An operator call's answer: `render` of its result, or its refusal."""
    try:
        result = await call()
    except directory.NoSuchCell as e:
        return _refused(404, e.reason, code="NO_SUCH_CELL")
    except directory.SnapshotMoved as e:
        return JSONResponse(e.answer, status_code=409)
    except directory.OperatorRefused as e:
        return _refused(409, e.reason)
    except directory.OrgTooLong as e:
        return _refused(400, e.reason, code="ORG_TOO_LONG")
    except directory.DirectoryUnavailable as e:
        # The change may have committed before the answer was lost (a COMMIT that waited
        # past its bound on the standby): the CLI matches this code.
        return _refused(503, e.reason, code="BACKEND_UNAVAILABLE")
    return JSONResponse(render(result))


def _control(body: dict[str, Any], *, claim: bool = False) -> directory.Control | JSONResponse:
    """Remove and validate the exact observed row; no caller may select a new token."""
    value = body.pop("expected", None)
    if not isinstance(value, dict):
        return _refused(
            409,
            "cell control fencing requires upgraded control clients and every router replica",
            code="CONTROL_UPGRADE_REQUIRED",
        )
    keys = set(directory.CONTROL_FIELDS) | (set() if claim else {"mutation_generation"})
    if set(value) != keys:
        return _refused(
            400,
            "expected contains the complete registration, fingerprint pair and claimed generation",
        )
    if type(value["is_first"]) is not bool or any(
        not isinstance(value[name], str) or "\x00" in value[name]
        for name in directory.CONTROL_IDENTITY
        if name != "is_first"
    ):
        return _refused(400, "expected registration has invalid field types")
    if any(
        value[name] is not None and not isinstance(value[name], dict)
        for name in ("current_fp", "next_fp")
    ) or _holds_nul(value):
        return _refused(400, "expected fingerprint pair contains JSON objects or null")
    generation = None
    if not claim:
        try:
            generation = UUID(value["mutation_generation"])
        except (TypeError, ValueError, AttributeError):
            return _refused(400, "expected mutation_generation is a UUID")
    return directory.Control({name: value[name] for name in directory.CONTROL_FIELDS}, generation)


def _limits(row: directory.Cell) -> dict[str, Any]:
    return {
        "cell": row.cell,
        "closed": row.closed,
        "placements_max": row.placements_max,
        "placed_orgs": row.placed,
        "next_credential_pending": bool(row.credential_next_sha256),
    }


async def _operator_answer(change: Callable[[], Awaitable[directory.Cell]]) -> JSONResponse:
    return await _answered(change, _limits)


def _attach_answer(found: directory.Attaching) -> dict[str, Any]:
    """A cell's row as the operator's read and the attach calls answer it."""
    row = found.row
    started = found.attach_started_at
    return {
        "cell": row.cell,
        "is_first": row.is_first,
        "host": row.host,
        "state": row.state,
        "mode": row.mode,
        "deployment_id": row.deployment_id,
        "placed_orgs": row.placed,
        "attach_started_at": started.isoformat() if started else None,
        "current_fp": row.current_fp,
        "next_fp": row.next_fp,
        "mutation_generation": str(row.mutation_generation),
        **{name: getattr(found, name) for name in directory._REGISTERED},
    }


async def _not_found(_request: Request) -> JSONResponse:
    return _refused(404, "the router answers no such path")


def build_app(router: Router | None = None) -> Starlette:
    router = router or Router()
    org_routes = OrgRoutes(router, placement_refusal)
    identity_routes = IdentityRoutes(org_routes)
    orgs_at = "/cells/v1/cells/{cell}/orgs"

    @asynccontextmanager
    async def _lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await router.close()
            await directory.close()

    return Starlette(
        routes=[
            Route("/cells/v1/placements", router.place, methods=["POST"]),
            Route("/cells/v1/operator/cells/{cell}/place", router.operator_place, methods=["POST"]),
            Route(
                "/cells/v1/operator/cells/{cell}/restore-read",
                router.restore_read,
                methods=["POST"],
            ),
            Route("/cells/v1/cells/{cell}", router.cell_state, methods=["GET"]),
            Route("/cells/v1/cells/{cell}/placement", router.placement, methods=["GET"]),
            Route("/cells/v1/cells/{cell}/capacity", router.capacity, methods=["GET"]),
            Route(orgs_at, org_routes.list, methods=["GET"]),
            Route(f"{orgs_at}/create", org_routes.create, methods=["POST"]),
            Route(f"{orgs_at}/update", org_routes.update, methods=["POST"]),
            Route(f"{orgs_at}/get", org_routes.get, methods=["GET"]),
            Route(f"{orgs_at}/changes", org_routes.changes, methods=["GET"]),
            Route(f"{orgs_at}/backfill", org_routes.backfill, methods=["POST"]),
            Route(f"{orgs_at}/reconciled", org_routes.reconciled, methods=["POST"]),
            Route(f"{orgs_at}/carry", org_routes.carry, methods=["POST"]),
            Route(f"{orgs_at}/claimed", org_routes.claimed, methods=["POST"]),
            Route(f"{orgs_at}/delete", org_routes.delete, methods=["POST"]),
            Route(f"{orgs_at}/deleted", org_routes.deleted, methods=["POST"]),
            Route(
                "/cells/v1/cells/{cell}/identity/{path}", identity_routes.route, methods=["POST"]
            ),
            Route(
                "/cells/v1/cells/{cell}/administration",
                router.administration_identity,
                methods=["GET"],
            ),
            Route("/cells/v1/operator/cells", router.administration_cells, methods=["GET"]),
            Route(
                "/cells/v1/operator/cells/{cell}/administration",
                router.administration_cells,
                methods=["GET"],
            ),
            Route("/cells/v1/operator/cells/{cell}/limit", router.set_limit, methods=["POST"]),
            Route(
                "/cells/v1/operator/cells/{cell}/administration",
                router.set_administration,
                methods=["POST"],
            ),
            Route("/cells/v1/operator/cells/{cell}/register", router.register, methods=["POST"]),
            Route(
                "/cells/v1/operator/cells/{cell}/credential",
                router.rotate_credential,
                methods=["POST"],
            ),
            Route("/cells/v1/operator/cells/{cell}", router.operator_cell, methods=["GET"]),
            Route("/cells/v1/operator/cells/{cell}/claim", router.claim, methods=["POST"]),
            Route(
                "/cells/v1/operator/cells/{cell}/addresses",
                router.addresses,
                methods=["GET", "POST"],
            ),
            Route(
                "/cells/v1/operator/cells/{cell}/configuration/placements",
                router.configuration_placements,
                methods=["POST"],
            ),
            Route(
                "/cells/v1/operator/cells/{cell}/configuration",
                router.configuration,
                methods=["POST"],
            ),
            Route("/cells/v1/operator/cells/{cell}", router.remove, methods=["DELETE"]),
            Route(
                "/cells/v1/operator/cells/{cell}/attach/begin",
                router.attach_begin,
                methods=["POST"],
            ),
            Route(
                "/cells/v1/operator/cells/{cell}/attach/place",
                router.attach_place,
                methods=["POST"],
            ),
            Route(
                "/cells/v1/operator/cells/{cell}/attach/enforced",
                router.attach_enforced,
                methods=["POST"],
            ),
            Route(
                "/cells/v1/operator/cells/{cell}/attach/serving",
                router.attach_serving,
                methods=["POST"],
            ),
            Route("/cells/lookup", router.lookup, methods=["GET"]),
            Route("/livez", router.livez, methods=["GET"]),
            Route("/readyz", router.readyz, methods=["GET"]),
            # Its own paths with any other method: never forwarded.
            Route("/livez", _own, methods=_METHODS),
            Route("/readyz", _own, methods=_METHODS),
            # `/cells/` is the router's own: a path it does not answer is not forwarded.
            Route("/cells/{rest:path}", _not_found, methods=_METHODS),
            Route("/{path:path}", router.forward, methods=_METHODS),
        ],
        lifespan=_lifespan,
    )
