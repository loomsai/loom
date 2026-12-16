"""Registration refuses conflicting or incomplete bounded reservation carriers."""

from __future__ import annotations

import contextlib
import copy
from dataclasses import asdict, replace

import pytest

from server.router import directory
from server.router.limits import MAX_BODY_BYTES, MAX_CELLS, MAX_RESERVATION_BYTES
from tests.unit.test_cell_register import _row
from tests.unit.test_cell_registration_pairs import _DirectoryConnection, _registration


class _ReservationConnection(_DirectoryConnection):
    def __init__(self, reg, reservations):
        super().__init__()
        self.reg = reg
        self.reservations = reservations
        self.reservation_reads = 0
        self.placed = {}  # org -> cell
        self.placement_reads = []

    async def fetchrow(self, sql, *args):
        if sql == "SELECT cell, state FROM loom_router.cells WHERE is_first":
            assert args == ()
            return {"cell": "first", "state": "serving"}
        if sql in (
            f"{directory._CELL_REGISTERED} WHERE cell = $1",
            f"{directory._CELL_REGISTERED} WHERE cell = $1 FOR UPDATE",
        ):
            assert args == (self.reg.cell,)
            return None
        raise AssertionError("unexpected registration row read")

    async def fetchval(self, sql, *args):
        known = {
            "SELECT cell FROM loom_router.cells "
            "WHERE credential_sha256 = $1 OR credential_next_sha256 = $1": (
                self.reg.credential_sha256,
            ),
            "SELECT cell FROM loom_router.cells WHERE deployment_id = $1": (
                self.reg.deployment_id,
            ),
            "SELECT cell FROM loom_router.cells WHERE host = $1 "
            "UNION ALL SELECT cell FROM loom_router.hosts WHERE host = $1 LIMIT 1": (
                self.reg.host,
            ),
        }
        assert sql in known, "unexpected registration scalar read"
        assert args == known[sql]
        return None

    async def fetch(self, sql, *args):
        if sql.startswith("SELECT n.org AS name, p.org, p.cell"):  # the spellings read
            self.placement_reads.append(args)
            return [
                {"name": name, "org": org, "cell": cell}
                for org, cell in sorted(self.placed.items())
                for name in args[0]
                if org.lower() == name.lower()
            ]
        if sql == "SELECT cell, bucket_prefix FROM loom_router.cells WHERE bucket = $1":
            assert args == (self.reg.bucket,)
            return []
        assert sql == directory._REGISTRATION_RESERVATIONS, "unexpected reservation read"
        assert args == (
            MAX_CELLS,
            MAX_RESERVATION_BYTES,
            MAX_BODY_BYTES,
        )
        self.reservation_reads += 1
        return copy.deepcopy(self.reservations)


def _scenario(kind):
    reg = _registration()
    reg.current_fp["fields"].update(bearer_issuers=["https://target.example"])
    other = copy.deepcopy(reg.current_fp)
    other["fields"].update(bearer_issuers=["https://other.example"])
    rows = [
        {
            "cell": "other",
            "current_fp": other,
            "next_fp": None,
            "keys_fp": "",
            "values_fit": True,
            "count_fits": True,
            "total_fits": True,
        }
    ]
    if kind == "current-current":
        other["fields"]["bearer_issuers"] = ["https://target.example"]
        reason = "shared bearer issuer reservation"
    elif kind == "next-current":
        pending = copy.deepcopy(reg.current_fp)
        pending["fields"]["bearer_issuers"] = ["https://pending.example"]
        reg = replace(reg, next_fp=pending)
        other["fields"]["bearer_issuers"] = ["https://pending.example"]
        reason = "shared bearer issuer reservation"
    elif kind == "current-next":
        pending = copy.deepcopy(other)
        pending["fields"]["bearer_issuers"] = ["https://target.example"]
        rows[0]["next_fp"] = pending
        reason = "shared bearer issuer reservation"
    elif kind == "same-keys":
        rows[0]["keys_fp"] = reg.keys_fp
        reason = "same root-secret fingerprint"
    elif kind == "unreadable":
        rows[0]["next_fp"] = {"v": True, "fields": {}}
        reason = "unreadable fingerprint reservation"
    elif kind == "too-many":
        rows[0].update(current_fp=None, next_fp=None, count_fits=False)
        reason = "cells, its most"
    elif kind == "too-large":
        rows[0].update(current_fp=None, next_fp=None, total_fits=False)
        reason = "bytes in total: shrink cell configurations"
    elif kind == "not-fits":
        rows[0].update(current_fp=None, next_fp=None, values_fit=False)
        reason = "pair value or keys_fp exceeds"
    elif kind == "null-pair":
        rows[0].update(current_fp=None, next_fp=None)
        reason = ""
    else:
        pending = copy.deepcopy(other)
        pending["fields"]["bearer_issuers"] = ["https://other-next.example"]
        rows[0]["next_fp"] = pending
        reason = ""
    return reg, rows, reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [
        "current-current",
        "next-current",
        "current-next",
        "same-keys",
        "unreadable",
        "too-many",
        "too-large",
        "not-fits",
        "disjoint",
        "null-pair",
    ],
)
async def test_registration_checks_the_complete_bounded_reservation_carrier(monkeypatch, kind):
    reg, rows, reason = _scenario(kind)
    before = copy.deepcopy((reg, rows))
    conn = _ReservationConnection(reg, rows)

    @contextlib.asynccontextmanager
    async def connection(**_kwargs):
        yield conn

    monkeypatch.setattr(directory, "_connection", connection)
    refusal = await directory.refusal_before_probe(reg)
    if reason:
        assert reason in refusal
        with pytest.raises(directory.OperatorRefused, match=reason):
            await directory.register(reg)
        assert conn.reservation_reads == 2
    else:
        assert refusal == ""
        assert conn.reservation_reads == 1
    assert conn.writes == []
    assert (reg, rows) == before


class _InsertingConnection(_ReservationConnection):
    async def fetchrow(self, sql, *args):
        if sql == f"{directory._CELL} WHERE cell = $1":
            return asdict(_row(self.reg))
        return await super().fetchrow(sql, *args)


@pytest.mark.asyncio
async def test_later_registration_records_its_pair_and_root_secret_fingerprint(monkeypatch):
    reg, rows, _ = _scenario("disjoint")
    conn = _InsertingConnection(reg, rows)

    @contextlib.asynccontextmanager
    async def connection(**_kwargs):
        yield conn

    monkeypatch.setattr(directory, "_connection", connection)
    _, written = await directory.register(reg)
    assert written
    [(sql, args)] = [w for w in conn.writes if w[0].startswith("INSERT INTO loom_router.cells ")]
    assert "upstream_url, current_fp, next_fp, keys_fp)" in sql
    assert args[-3:] == (reg.current_fp, reg.next_fp, "keys-eu-2")


@pytest.mark.asyncio
async def test_later_registration_audits_its_root_secret_fingerprint(monkeypatch):
    reg, rows, _ = _scenario("disjoint")
    conn = _InsertingConnection(reg, rows)

    @contextlib.asynccontextmanager
    async def connection(**_kwargs):
        yield conn

    monkeypatch.setattr(directory, "_connection", connection)
    await directory.register(reg)
    [(_, args)] = [w for w in conn.writes if w[0].startswith("INSERT INTO loom_router.audit ")]
    assert args[0] == "register"
    assert args[1]["keys_fp"] == "keys-eu-2" and args[1]["fingerprints_written"] is True


@pytest.mark.parametrize(
    "placed,why",
    [
        ({"globex": "first"}, "org 'globex' is placed in cell 'first'"),
        ({"Globex": "first"}, "configured org 'globex' is another spelling of org 'Globex'"),
    ],
)
@pytest.mark.asyncio
async def test_later_registration_refuses_an_org_attach_would_refuse(monkeypatch, placed, why):
    """Attach refuses a configured org placed in another cell, and another spelling of
    one, so the pair that names one never registers. The end-user orgs a value of the build
    before this one lists are no reservation."""
    reg, rows, _ = _scenario("disjoint")
    reg.current_fp["fields"]["configured_orgs"] = ["acme", "globex"]
    reg.current_fp["fields"]["end_user_orgs"] = ["partner", "target-*"]
    conn = _ReservationConnection(reg, rows)
    conn.placed = placed

    @contextlib.asynccontextmanager
    async def connection(**_kwargs):
        yield conn

    monkeypatch.setattr(directory, "_connection", connection)
    assert await directory.refusal_before_probe(reg) == why
    with pytest.raises(directory.OperatorRefused, match=why):
        await directory.register(reg)
    assert conn.placement_reads == [(["acme", "globex"],)] * 2
    assert conn.writes == []
