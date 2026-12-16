"""Org hosts and end-user tokens at the router (server/router/routing.py,
server/router/org_hosts.py; docs/architecture/cells.md, "Org hosts" and rule 3):
`<org>.<suffix>` goes to the cell the org is placed on, from a placement set held in
memory, once that cell's fingerprint carries the router's suffix, and so does an end-user
token naming the org, whatever the suffix."""

from __future__ import annotations

import asyncio
import base64
import json
import random
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from server.router import app as router_app
from server.router import directory, org_hosts, routing
from server.settings import settings
from tests.unit.clock_fake import ManualClock

SHARED = "loom.example"
SUFFIX = "orgs.example"


def _cells(eu2_suffix: str = SUFFIX) -> list[dict[str, Any]]:
    return [
        {
            "cell": "eu-1",
            "host": SHARED,
            "state": "serving",
            "is_first": True,
            "issuers": ["https://loom.example"],
            "upstream_url": "http://eu-1.internal:7777",
            "org_host_suffix": SUFFIX,
        },
        {
            "cell": "eu-2",
            "host": "eu-2.example",
            "state": "serving",
            "is_first": False,
            "issuers": ["https://eu-2.example"],
            "upstream_url": "http://eu-2.internal:7777",
            "org_host_suffix": eu2_suffix,
        },
    ]


def _table(cells: list[dict[str, Any]] | None = None, **kw: Any) -> routing.Table:
    return routing.build(
        cells if cells is not None else _cells(),
        kw.pop("aliases", []),
        shared_host=SHARED,
        passthrough="http://passthrough:7777",
        org_host_suffix=kw.pop("suffix", SUFFIX),
    )


def _to(table: routing.Table, host: str, orgs: dict[str, str], **kw: Any) -> str | int:
    d = routing.decide(table, host=host, path="/v1/memory.set", org_cells=orgs, **kw)
    return d.upstream or d.status


ORGS = {"acme": "eu-2", "beta": "eu-1"}


def test_an_org_host_goes_to_the_cell_the_org_is_placed_on() -> None:
    table = _table()
    assert _to(table, "acme.orgs.example", ORGS) == "http://eu-2.internal:7777"
    assert _to(table, "Beta.Orgs.Example:443", ORGS) == "http://eu-1.internal:7777"


@pytest.mark.parametrize("eu2_suffix", [None, "", "other.example"])
def test_a_cell_without_the_routers_suffix_leaves_only_its_own_orgs_on_421(eu2_suffix) -> None:
    table = _table(_cells(eu2_suffix))
    assert _to(table, "acme.orgs.example", ORGS) == 421
    assert _to(table, "beta.orgs.example", ORGS) == "http://eu-1.internal:7777"
    assert _to(table, "eu-2.example", ORGS) == "http://eu-2.internal:7777"  # its own host


@pytest.mark.parametrize(
    "host",
    [
        "nobody.orgs.example",  # placed nowhere
        "a.acme.orgs.example",  # two labels
        "xn--acme.orgs.example",  # not a name the rule gives
        "-acme.orgs.example",
        "orgs.example",  # the suffix itself
        "acme.orgs.example.evil",
    ],
)
def test_a_host_that_names_no_routable_org_answers_421(host: str) -> None:
    d = routing.decide(_table(), host=host, path="/v1/x", org_cells=ORGS)
    assert d.status == 421 and d.reason.startswith("no cell answers for host")


def test_a_reserved_name_has_no_org_host_even_for_an_org_an_admin_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # org.create takes a reserved name for a platform admin, with legacy_name false, so
    # the placement set holds it; the deployment may serve such a host itself.
    monkeypatch.setattr(settings, "org_reserved_names", "billing")
    orgs = dict.fromkeys(["www", "mcp", "billing", "acme"], "eu-2")
    table = _table()
    for label in ("www", "mcp", "billing"):  # built-in, configured
        assert _to(table, f"{label}.orgs.example", orgs) == 421
    assert _to(table, "acme.orgs.example", orgs) == "http://eu-2.internal:7777"


def test_a_cell_registered_after_an_org_of_its_label_leaves_the_org_host_routing() -> None:
    # Self-service created eu-3 before any cell eu-3 existed; the cell's host label keeps
    # new orgs from the name, not this one, and no cell host sits under the suffix.
    orgs = {"eu-3": "eu-1", "loom": "eu-2"}  # loom: the shared host's label
    before = _table()
    assert _to(before, "eu-3.orgs.example", orgs) == "http://eu-1.internal:7777"
    later = {**_cells()[1], "cell": "eu-3", "host": "eu-3.example", "issuers": []}
    after = _table([*_cells(), later])
    assert _to(after, "eu-3.orgs.example", orgs) == "http://eu-1.internal:7777"
    assert _to(after, "loom.orgs.example", orgs) == "http://eu-2.internal:7777"


def test_with_no_suffix_no_host_is_an_org_host() -> None:
    assert _to(_table(suffix=""), "acme.orgs.example", ORGS) == 421


def test_an_exact_host_wins_over_an_org_host() -> None:
    cells = _cells()
    cells[1]["host"] = "acme.orgs.example"  # registered before the suffix was set
    assert _to(_table(cells), "acme.orgs.example", {"acme": "eu-1"}) == (
        "http://eu-2.internal:7777"
    )


def test_an_org_with_no_directory_row_has_no_org_host_but_its_tokens_route() -> None:
    orgs = {"early": "eu-2"}
    table = _table()
    assert _to(table, "early.orgs.example", orgs, hostless={"early"}) == 421
    auth = f"Bearer {_end_user_token('chat-app', 'early')}"
    assert _to(table, SHARED, orgs, hostless={"early"}, authorization=auth) == (
        "http://eu-2.internal:7777"
    )


def test_a_bearer_on_the_shared_host_still_goes_by_its_issuer() -> None:
    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    token = f"{part({'alg': 'HS256'})}.{part({'iss': 'https://eu-2.example'})}.sig"
    auth = f"Bearer {token}"
    assert _to(_table(), SHARED, ORGS, authorization=auth) == "http://eu-2.internal:7777"


# The placement set, over a feed fake with the directory's semantics.


class _Feed:
    """loom_router.org_feed joined to placements and org_directory: one entry per org,
    moved to the end with a new seq on every change."""

    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.seq = 0
        self.reads = 0
        self.down = False

    def put(
        self, org: str, cell: str, state: str | None = "active", legacy: bool | None = False
    ) -> None:
        self.seq += 1
        self.entries[org] = {
            "org": org,
            "seq": self.seq,
            "cell": cell,
            "state": state,
            "legacy_name": legacy if state is not None else None,
        }

    async def read(
        self, after: int, limit: int, top: int | None = None
    ) -> tuple[int, list[dict[str, Any]]]:
        self.reads += 1
        if self.down:
            raise directory.DirectoryUnavailable("the directory could not be read: OSError")
        if top is None:
            top = max((e["seq"] for e in self.entries.values()), default=0)
        rows = sorted(
            (e for e in self.entries.values() if after < e["seq"] <= top), key=lambda e: e["seq"]
        )
        return top, [dict(r) for r in rows[:limit]]


@pytest.fixture
def feed(monkeypatch: pytest.MonkeyPatch) -> _Feed:
    feed = _Feed()
    monkeypatch.setattr(directory, "org_feed", feed.read)
    return feed


def _load(placements: org_hosts.Placements, now: float = 0.0) -> None:
    asyncio.run(placements.refresh(now))


def test_a_load_from_seq_0_holds_every_placed_org(feed: _Feed) -> None:
    feed.put("acme", "eu-2")
    feed.put("beta", "eu-1")
    feed.put("Old_Org", "eu-1", legacy=True)
    feed.put("gone", "eu-1", state="deleted")
    feed.put("early", "eu-1", state=None)  # placed before the directory, not backfilled
    placements = org_hosts.Placements()
    _load(placements)
    assert placements.cells == {
        "acme": "eu-2",
        "beta": "eu-1",
        "Old_Org": "eu-1",
        "gone": "eu-1",
        "early": "eu-1",
    }
    assert placements.hostless == {"Old_Org", "gone", "early"}  # no org host; tokens route
    assert placements.cursor == feed.seq and placements.loaded_at == 0.0


def test_a_load_reads_the_feed_in_pages(feed: _Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org_hosts, "PAGE", 2)
    for n in range(5):
        feed.put(f"org{n}", "eu-1")
    placements = org_hosts.Placements()
    _load(placements)
    assert len(placements.cells) == 5 and feed.reads == 3


def test_each_feed_entry_changes_the_set_within_one_refresh(feed: _Feed) -> None:
    feed.put("acme", "eu-2")
    feed.put("early", "eu-1", state=None)
    placements = org_hosts.Placements()
    _load(placements)
    feed.put("new", "eu-1")  # a create
    feed.put("acme", "eu-2", state="deleted")
    feed.put("early", "eu-1", legacy=True)  # backfilled, with its legacy mark
    feed.put("later", "eu-2", state=None)
    feed.put("later", "eu-2")  # its backfill row
    _load(placements, 5.0)
    assert placements.cells == {"acme": "eu-2", "new": "eu-1", "later": "eu-2", "early": "eu-1"}
    assert placements.hostless == {"acme", "early"}
    feed.put("new", "eu-2")  # a placement that moved
    feed.put("early", "eu-1", state="deleted")
    _load(placements, 10.0)
    assert placements.cells == {"acme": "eu-2", "new": "eu-2", "later": "eu-2", "early": "eu-1"}
    assert placements.hostless == {"acme", "early"}


def test_a_feed_below_the_cursor_is_read_again_from_seq_0(feed: _Feed) -> None:
    feed.put("acme", "eu-2")
    feed.put("beta", "eu-1")
    placements = org_hosts.Placements()
    _load(placements)
    # The directory restored from a backup taken before beta: its feed ends lower.
    feed.entries = {"acme": feed.entries["acme"]}
    feed.seq = 1
    _load(placements, 5.0)
    assert placements.cells == {"acme": "eu-2"} and placements.cursor == 1


def test_a_failed_refresh_keeps_the_set(feed: _Feed) -> None:
    feed.put("acme", "eu-2")
    placements = org_hosts.Placements()
    _load(placements)
    feed.down = True
    with pytest.raises(directory.DirectoryUnavailable):
        _load(placements, 5.0)
    assert placements.cells == {"acme": "eu-2"} and placements.loaded_at == 0.0


# Through the router app.


class _Body(httpx.AsyncByteStream):
    async def __aiter__(self):  # type: ignore[override]
        yield b"ok"


class _Upstream(httpx.AsyncBaseTransport):
    """The cells behind the router: which one each request reached."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request.url.host)
        return httpx.Response(200, stream=_Body())


@pytest.fixture
def routed(
    monkeypatch: pytest.MonkeyPatch, feed: _Feed
) -> Iterator[tuple[TestClient, _Upstream, dict[str, Any]]]:
    state: dict[str, Any] = {"reads": 0, "pings": 0}

    async def _routing() -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
        state["reads"] += 1
        return _cells(), []

    async def _ping() -> None:
        state["pings"] += 1

    monkeypatch.setattr(directory, "routing", _routing)
    monkeypatch.setattr(directory, "ping", _ping)
    monkeypatch.setattr(settings, "router_shared_host", SHARED)
    monkeypatch.setattr(settings, "router_upstream_url", "http://passthrough:7777")
    monkeypatch.setattr(settings, "org_host_suffix", SUFFIX)
    upstream = _Upstream()
    clock = ManualClock()
    router = router_app.Router(clock=clock)
    router._http = router_app.proxy_client(upstream)
    state["clock"], state["router"] = clock, router
    with TestClient(router_app.build_app(router)) as client:
        yield client, upstream, state


def _get(client: TestClient, host: str) -> int:
    return client.get("/v1/health", headers={"host": host}).status_code


def _refresh_window(client: TestClient, state: dict[str, Any]) -> None:
    """One refresh window passes and the refresh a request would start behind it runs."""
    state["clock"].advance(settings.router_directory_cache_s)
    client.portal.call(state["router"]._refresh)  # type: ignore[union-attr]


def test_the_router_is_not_ready_until_the_set_has_loaded(routed, feed: _Feed) -> None:
    client, _, state = routed
    feed.put("acme", "eu-2")
    feed.down = True
    r = client.get("/readyz")
    assert r.status_code == 503 and "placement set" in r.json()["error"]
    feed.down = False
    state["clock"].advance(settings.router_directory_cache_s)
    r = client.get("/readyz")
    assert r.status_code == 200
    assert r.json()["placement_set"] == {"age_s": 0.0}  # the age, never the org count


def test_random_labels_read_no_directory_and_a_real_org_keeps_routing(routed, feed: _Feed) -> None:
    client, upstream, state = routed
    feed.put("acme", "eu-2")
    assert _get(client, "acme.orgs.example") == 200
    reads, feed_reads = state["reads"], feed.reads
    rng = random.Random(7)
    for _ in range(50):
        assert _get(client, f"{rng.choice('xyz')}{rng.randrange(10**6)}.orgs.example") == 421
        assert _get(client, "acme.orgs.example") == 200
    assert (state["reads"], feed.reads) == (reads, feed_reads)
    assert upstream.seen.count("eu-2.internal") == 51


def test_a_new_org_routes_within_one_refresh(routed, feed: _Feed) -> None:
    client, upstream, state = routed
    feed.put("acme", "eu-2")
    assert _get(client, "acme.orgs.example") == 200
    feed.put("new", "eu-1")
    assert _get(client, "new.orgs.example") == 421  # the client retries
    _refresh_window(client, state)
    assert _get(client, "new.orgs.example") == 200 and upstream.seen[-1] == "eu-1.internal"


def test_a_stale_set_sends_a_deleted_org_to_its_cell_until_a_refresh_lands(
    routed, feed: _Feed
) -> None:
    client, upstream, state = routed
    feed.put("acme", "eu-2")
    assert _get(client, "acme.orgs.example") == 200
    feed.put("acme", "eu-2", state="deleted")
    feed.down = True
    _refresh_window(client, state)
    # The cell holds the deletion and answers it; the router's set is only stale.
    assert _get(client, "acme.orgs.example") == 200
    _refresh_window(client, state)
    r = client.get("/readyz")
    assert r.json()["placement_set"]["age_s"] == 2 * settings.router_directory_cache_s
    feed.down = False
    _refresh_window(client, state)
    assert _get(client, "acme.orgs.example") == 421


def test_with_no_suffix_the_set_still_routes_end_user_tokens(
    monkeypatch: pytest.MonkeyPatch, feed: _Feed
) -> None:
    async def _routing() -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
        return _cells(""), []

    async def _ping() -> None:
        return None

    monkeypatch.setattr(directory, "routing", _routing)
    monkeypatch.setattr(directory, "ping", _ping)
    monkeypatch.setattr(settings, "router_shared_host", SHARED)
    monkeypatch.setattr(settings, "org_host_suffix", "")
    feed.put("acme", "eu-2")
    upstream = _Upstream()
    router = router_app.Router()
    router._http = router_app.proxy_client(upstream)
    with TestClient(router_app.build_app(router)) as client:
        assert client.get("/readyz").json() == {"status": "ok", "placement_set": {"age_s": 0.0}}
        assert _get(client, "acme.orgs.example") == 421  # no org hosts
        token = _end_user_token("chat-app", "acme")
        r = client.get("/v1/health", headers={"host": SHARED, "authorization": f"Bearer {token}"})
        assert r.status_code == 200 and upstream.seen == ["eu-2.internal"]
    assert feed.reads >= 1


def _end_user_token(iss: str, org: str | None) -> str:
    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    claims = {"iss": iss, "sub": "user:u-1"} | ({"org": org} if org is not None else {})
    return f"{part({'alg': 'RS256'})}.{part(claims)}.sig"


def test_end_user_tokens_go_to_their_orgs_cells_reading_no_directory(routed, feed: _Feed) -> None:
    """One platform issuer for orgs on two cells: each token reaches its org's cell, a
    legacy or deleted org's included (the cell answers the deletion), an org placed nowhere
    yet goes to the first cell, and a token naming no org is refused. No request reads the
    directory."""
    client, upstream, state = routed
    feed.put("acme", "eu-2")
    feed.put("beta", "eu-1")
    feed.put("Old_Org", "eu-2", legacy=True)
    feed.put("gone", "eu-2", state="deleted")
    assert _get(client, "acme.orgs.example") == 200  # the set is loaded
    reads, feed_reads = state["reads"], feed.reads
    upstream.seen.clear()

    def send(org: str | None) -> int:
        auth = f"Bearer {_end_user_token('chat-app', org)}"
        return client.get("/v1/health", headers={"host": SHARED, "authorization": auth}).status_code

    orgs = ("acme", "beta", "Old_Org", "gone", "unplaced")
    assert [send(org) for org in orgs] == [200] * 5
    assert upstream.seen == [f"{c}.internal" for c in ("eu-2", "eu-1", "eu-2", "eu-2", "eu-1")]
    assert send(None) == 401
    assert _get(client, "old_org.orgs.example") == 421  # a legacy name has no org host
    assert _get(client, "gone.orgs.example") == 421  # nor has a deleted org
    assert (state["reads"], feed.reads) == (reads, feed_reads)


class _Json(httpx.AsyncByteStream):
    def __init__(self, body: dict[str, Any]) -> None:
        self.body = json.dumps(body).encode()

    async def __aiter__(self):  # type: ignore[override]
        yield self.body


def _answer(status: int, **body: Any) -> httpx.Response:
    """A cell's answer, streamed as a real connection's is."""
    return httpx.Response(status, headers={"content-type": "application/json"}, stream=_Json(body))


class _Cells(httpx.AsyncBaseTransport):
    """Two cells behind the router, each running its own token check and tenancy check
    (`authenticate_token`, `tenancy.ensure_held`) over stores that place acme on eu-1 and
    beta on eu-2."""

    PLACED = {"acme": "eu-1", "beta": "eu-2"}

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch

    def _become(self, name: str) -> None:
        """This process is now cell `name`, its rows read and none of its orgs held yet."""
        import time

        from server.auth import tenancy
        from server.core import cell

        m = self.monkeypatch
        m.setattr(settings, "cell", name)
        view = cell._View(
            read_at=time.monotonic(),
            first=(name == "eu-1", name),
            mode="enforced",
            current=cell.as_value(cell.mine()),
        )
        m.setattr(cell, "_view", view)
        m.setattr(tenancy, "_held", set())
        tenancy._elsewhere.clear()
        tenancy._not_held.clear()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        from server.auth import tenancy
        from server.auth.jwt import TokenError, authenticate_token
        from server.core.errors import LoomServerError

        name = request.url.host.split(".")[0]
        self._become(name)
        token = request.headers["authorization"].removeprefix("Bearer ")
        try:
            auth = await authenticate_token(token)
            await tenancy.ensure_held(auth.org, auth)
        except TokenError:
            return _answer(401, cell=name)
        except LoomServerError as e:
            return _answer(e.status_code, cell=name, code=e.code)
        return _answer(200, cell=name, org=auth.org)


def test_two_cells_serve_their_own_orgs_end_user_tokens(
    routed, feed: _Feed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two cells behind one router, neither listing the platform end-user issuer: a token
    for beta on the shared host is verified and served by eu-2, one for acme by eu-1, and
    acme's token at eu-2's own host is verified there and answered 409 WRONG_CELL. A
    forged org claim reaches the claimed org's cell and fails its signature check there."""
    from server.auth import tenancy
    from server.core import cell, org_registry, pg
    from tests import end_user_issuer

    client, _, state = routed
    private, public = end_user_issuer.new_key()
    monkeypatch.setattr(
        settings,
        "jwt_end_user_issuers_json",
        end_user_issuer.issuers_setting(public, orgs=["acme", "beta"]),
    )
    monkeypatch.setattr(settings, "storage_authority", "postgres")  # a cell needs it
    monkeypatch.setattr(pg, "enabled", lambda: False)  # no org issuer rows here

    async def holds(sql: str, org: str) -> Any:
        assert sql == tenancy._HOLDS
        return 1 if _Cells.PLACED.get(org) == settings.cell else None

    async def placed(org: str) -> tuple[str, str]:  # the router's placement answer
        return _Cells.PLACED[org], cell.deployment_id()

    async def active(org: str) -> org_registry.RegistryAnswer:
        return org_registry.RegistryAnswer("active", required=False)

    monkeypatch.setattr(pg, "fetchval", holds)
    monkeypatch.setattr(tenancy, "_place_once", placed)
    monkeypatch.setattr(org_registry, "lookup", active)
    for org, c in _Cells.PLACED.items():
        feed.put(org, c)
    state["router"]._http = router_app.proxy_client(_Cells(monkeypatch))

    def send(host: str, org: str) -> tuple[int, dict[str, Any]]:
        token = end_user_issuer.mint(org, "u-1", private_pem=private)
        r = client.get("/v1/health", headers={"host": host, "authorization": f"Bearer {token}"})
        return r.status_code, r.json()

    assert send(SHARED, "beta") == (200, {"cell": "eu-2", "org": "beta"})
    assert send(SHARED, "acme") == (200, {"cell": "eu-1", "org": "acme"})
    assert send("eu-2.example", "acme") == (409, {"cell": "eu-2", "code": "WRONG_CELL"})
    acme = end_user_issuer.mint("acme", "u-1", private_pem=private)
    head, payload, signature = acme.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    forged_payload = base64.urlsafe_b64encode(json.dumps(claims | {"org": "beta"}).encode())
    forged = f"{head}.{forged_payload.decode().rstrip('=')}.{signature}"
    r = client.get("/v1/health", headers={"host": SHARED, "authorization": f"Bearer {forged}"})
    assert (r.status_code, r.json()) == (401, {"cell": "eu-2"})


# Boot and registration refuse a cell host under the suffix.


def test_boot_refuses_a_suffix_that_is_no_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.cli import router as router_cli

    monkeypatch.setattr(settings, "router_pg_dsn", "postgres://h/router")
    monkeypatch.setattr(settings, "pg_dsn", "postgres://h/loom")
    monkeypatch.setattr(settings, "org_host_suffix", "bad..host")
    assert router_cli._refusal() == "LOOM_ORG_HOST_SUFFIX names no valid host"
    monkeypatch.setattr(settings, "org_host_suffix", "orgs.example.com")
    assert router_cli._refusal() == ""


def test_boot_refuses_a_suffix_over_the_shared_or_a_registered_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.cli import router as router_cli

    aliases = [("eu-2.orgs.example", "eu-2")]

    async def _routing() -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
        return _cells(), aliases

    monkeypatch.setattr(directory, "routing", _routing)
    monkeypatch.setattr(settings, "org_host_suffix", SUFFIX)
    monkeypatch.setattr(settings, "router_shared_host", "")
    assert (
        asyncio.run(router_cli._covered_host()) == "LOOM_ORG_HOST_SUFFIX covers eu-2.orgs.example"
    )
    aliases.clear()
    assert asyncio.run(router_cli._covered_host()) == ""
    # Before the first cell registers, the shared host is in no cells row.
    monkeypatch.setattr(settings, "router_shared_host", "loom.orgs.example")
    assert (
        asyncio.run(router_cli._covered_host()) == "LOOM_ORG_HOST_SUFFIX covers loom.orgs.example"
    )

    async def _down() -> Any:
        raise directory.DirectoryUnavailable("the directory could not be read: OSError")

    monkeypatch.setattr(directory, "routing", _down)
    assert "cannot be read" in asyncio.run(router_cli._covered_host())


class _Conn:
    """A directory connection that records statements and holds no rows."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, sql: str, *args: Any) -> None:
        self.statements.append(sql)

    async def fetchrow(self, sql: str, *args: Any) -> None:
        self.statements.append(sql)

    async def fetchval(self, sql: str, *args: Any) -> None:
        self.statements.append(sql)

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.statements.append(sql)
        return []

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield


def _registration(host: str) -> directory.Registration:
    return directory.Registration(
        cell="eu-3",
        host=host,
        deployment_id="dep-3",
        credential_sha256="c" * 64,
        bucket="",
        bucket_prefix="",
        probe_url="http://eu-3.internal:7790",
        is_first=False,
        tenancy_rows=0,
        state_rows=0,
        prefix_objects=0,
        processes_without_cell=0,
    )


def test_registration_refuses_a_cell_host_under_the_suffix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn()

    @asynccontextmanager
    async def _connection(**_kw: Any) -> AsyncIterator[_Conn]:
        yield conn

    monkeypatch.setattr(directory, "_connection", _connection)
    monkeypatch.setattr(settings, "org_host_suffix", SUFFIX)
    reg = _registration("acme.orgs.example")
    refusal = "LOOM_ORG_HOST_SUFFIX covers acme.orgs.example"
    assert asyncio.run(directory.refusal_before_probe(reg)) == refusal
    with pytest.raises(directory.OperatorRefused, match=refusal):
        asyncio.run(directory.register(reg))
    assert not [s for s in conn.statements if "INSERT" in s]
