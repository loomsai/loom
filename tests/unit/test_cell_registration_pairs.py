"""Later registration closes its accepted pair before publishing any directory row."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
from dataclasses import replace
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient

from server.router import app as router_app
from server.router import directory
from server.router.limits import MAX_BODY_BYTES
from server.settings import settings
from tests.unit.test_cell_register import OPERATOR, SHA, _body, _Listener, _post, _row
from tests.unit.test_router_attach import CURRENT


def _later_body() -> dict[str, Any]:
    current = copy.deepcopy(CURRENT)
    current["fields"].update(public_host="eu-2.loom.example", oauth_issuer_host="eu-2.loom.example")
    return _body(
        host="eu-2.loom.example",
        probe_url="http://eu-2.internal:7790",
        current_fp=current,
        next_fp=None,
        keys_fp="keys-eu-2",
    )


@pytest.fixture
def pair_router(monkeypatch):
    monkeypatch.setattr(
        settings, "router_operator_sha256", hashlib.sha256(OPERATOR.encode()).hexdigest()
    )
    monkeypatch.setattr(settings, "router_shared_host", "loom.example")
    monkeypatch.setattr(settings, "router_upstream_probe_url", "http://upstream.internal:7790")
    monkeypatch.setattr(settings, "router_upstream_url", "http://upstream.internal:7777")
    listener = _Listener()
    written = []

    async def refusal(_reg):
        return ""

    async def register(reg):
        written.append(reg)
        return _row(reg), True

    monkeypatch.setattr(directory, "refusal_before_probe", refusal)
    monkeypatch.setattr(directory, "register", register)
    router = router_app.Router(probe_transport=httpx.MockTransport(listener))
    with TestClient(router_app.build_app(router)) as client:
        yield client, listener, written


@pytest.mark.parametrize(
    "fault",
    [
        "missing-both",
        "missing-current",
        "missing-next",
        "current-type",
        "foreign",
        "first",
        "missing-keys",
        "first-keys",
        "two-org-sets",
    ],
)
def test_http_registration_rejects_an_unclosed_pair_before_proof(pair_router, fault):
    client, listener, written = pair_router
    body = _later_body()
    if fault == "missing-both":
        del body["current_fp"], body["next_fp"]
    elif fault == "missing-current":
        del body["current_fp"]
    elif fault == "missing-next":
        del body["next_fp"]
    elif fault == "current-type":
        body["current_fp"] = []
    elif fault == "foreign":
        body["current_fp"]["fields"]["deployment_id"] = "dep-other"
    elif fault == "first":
        body = _body(current_fp=copy.deepcopy(CURRENT), next_fp=None)
    elif fault == "missing-keys":
        del body["keys_fp"]
    elif fault == "two-org-sets":
        body["next_fp"] = copy.deepcopy(body["current_fp"])
        body["next_fp"]["fields"]["configured_orgs"] = ["acme"]
    else:
        body = _body(keys_fp="keys-eu-1")
    answer = _post(client, body, cell="eu-2")
    assert answer.status_code in {400, 413}
    assert listener.asked == []
    assert written == []


def test_http_registration_stores_a_later_pair_naming_an_unplaced_configured_org(pair_router):
    """A later cell's configured org placed nowhere is a reservation: the pair registers."""
    client, listener, written = pair_router
    body = _later_body()
    body["current_fp"]["fields"]["configured_orgs"] = ["acme"]
    answer = _post(client, body, cell="eu-2")
    assert answer.status_code == 200 and answer.json()["registered"] is True
    assert listener.asked == ["http://eu-2.internal:7790/v1/health/deployment"]
    (reg,) = written
    assert reg.current_fp == body["current_fp"] and reg.next_fp is None
    assert reg.current_fp["fields"]["configured_orgs"] == ["acme"]


def test_http_registration_bounds_the_pair_as_it_is_stored(pair_router):
    """The body fits its cap as UTF-8, but the pair re-encodes with escaped non-ASCII
    characters past the bound."""
    client, listener, written = pair_router
    body = _later_body()
    body["current_fp"]["fields"]["opaque"] = "\u00e9" * (MAX_BODY_BYTES // 3)
    raw = json.dumps(body, ensure_ascii=False).encode()
    assert len(raw) <= MAX_BODY_BYTES
    answer = client.post(
        "/cells/v1/operator/cells/eu-2/register",
        content=raw,
        headers={"Authorization": f"Bearer {OPERATOR}", "Content-Type": "application/json"},
    )
    assert answer.status_code == 400
    assert answer.json()["error"] == "the registration fingerprint pair exceeds 48 KiB"
    assert listener.asked == []
    assert written == []


def test_http_registration_names_the_upgrade_to_an_older_later_prepare(pair_router):
    client, listener, written = pair_router
    body = _later_body()
    for name in ("upstream_url", "current_fp", "next_fp", "keys_fp"):
        del body[name]
    answer = _post(client, body, cell="eu-2")
    assert answer.status_code == 400
    reason = answer.json()["error"]
    assert "upgraded `loom cell prepare`" in reason
    assert all(name in reason for name in ("upstream_url", "current_fp", "next_fp", "keys_fp"))
    assert listener.asked == []
    assert written == []


def test_http_registration_asks_a_later_prepare_without_addresses_for_its_probe_url(
    pair_router,
):
    client, listener, written = pair_router
    body = _later_body()
    del body["probe_url"], body["upstream_url"]
    answer = _post(client, body, cell="eu-2")
    assert answer.status_code == 400
    assert answer.json()["error"] == "a later cell names its probe_url"
    assert listener.asked == []
    assert written == []


def _registration() -> directory.Registration:
    body = _later_body()
    return directory.Registration(
        cell="eu-2",
        host=body["host"],
        deployment_id=body["deployment_id"],
        credential_sha256=SHA,
        bucket=body["bucket"],
        bucket_prefix=body["bucket_prefix"],
        probe_url=body["probe_url"],
        upstream_url=body["upstream_url"],
        is_first=False,
        tenancy_rows=0,
        state_rows=0,
        prefix_objects=0,
        processes_without_cell=0,
        current_fp=body["current_fp"],
        next_fp=body["next_fp"],
        keys_fp=body["keys_fp"],
    )


class _DirectoryConnection:
    def __init__(self, held=None, *, first=True):
        self.held = held
        self.first = first
        self.writes = []

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql, *args):
        if sql.startswith(("INSERT ", "UPDATE ", "DELETE ")):
            self.writes.append((sql, copy.deepcopy(args)))
        return ""

    async def fetchrow(self, sql, *args):
        if "WHERE is_first" in sql:
            return {"cell": "first", "state": "serving", "mode": "enforced"} if self.first else None
        if "WHERE cell = $1" in sql:
            return copy.deepcopy(self.held)
        if sql.startswith("SELECT org, cell FROM loom_router.placements "):
            return None
        raise AssertionError("unexpected directory read")

    async def fetchval(self, _sql, *_args):
        return None

    async def fetch(self, _sql, *_args):
        return []


@pytest.fixture
def directory_connection(monkeypatch):
    def connect(held=None, *, first=True):
        conn = _DirectoryConnection(held, first=first)

        @contextlib.asynccontextmanager
        async def connection(**_kwargs):
            yield conn

        monkeypatch.setattr(directory, "_connection", connection)
        return conn

    return connect


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["blank-old", "blank-row", "changed-current", "changed-next", "changed-keys", "exact"],
)
async def test_registration_rerun_preserves_the_exact_published_pair(directory_connection, fault):
    reg = _registration()
    held = {
        **vars(_row(reg)),
        "bucket": reg.bucket,
        "bucket_prefix": reg.bucket_prefix,
        "probe_url": reg.probe_url,
        "upstream_url": reg.upstream_url,
        "current_fp": copy.deepcopy(reg.current_fp),
        "next_fp": copy.deepcopy(reg.next_fp),
        "keys_fp": reg.keys_fp,
    }
    if fault == "blank-old":
        held["current_fp"] = None
    elif fault == "blank-row":
        held.update(upstream_url="", current_fp=None, next_fp=None, keys_fp="")
    elif fault == "changed-current":
        reg.current_fp["fields"]["opaque"] = "changed"
    elif fault == "changed-next":
        reg = replace(reg, next_fp=copy.deepcopy(reg.current_fp))
        reg.next_fp["fields"]["opaque"] = "pending"
    elif fault == "changed-keys":
        reg = replace(reg, keys_fp="keys-rotated")
    before = copy.deepcopy(held)
    conn = directory_connection(held)
    if fault == "exact":
        assert directory._rerun_refusal(held, reg) == ""
        row, written = await directory.register(reg)
        assert written is False
        assert row.current_fp == reg.current_fp
        assert row.next_fp == reg.next_fp
    else:
        why = directory._rerun_refusal(held, reg)
        assert why
        if fault in ("changed-current", "changed-next"):
            assert "registered with another fingerprint pair" in why
            assert "loom cell remove --cell eu-2" in why
        if fault == "changed-keys":
            assert "another root secret than it was prepared with" in why
            assert "loom cell remove --cell eu-2" in why
        if fault == "blank-row":
            assert why == (
                "cell 'eu-2' is registered with a blank upstream, which prepare never fills: "
                "a cell with no placements may clear its state (fenced state cleanup), run "
                "`loom cell remove --cell eu-2` and prepare again"
            )
        with pytest.raises(directory.OperatorRefused) as refused:
            await directory.register(reg)
        assert refused.value.reason == why
    assert conn.writes == []
    assert held == before
