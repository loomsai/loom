"""Fresh cell credentials and complete public identities gate administration reads."""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
from starlette.testclient import TestClient

from server.router import app as router_app
from server.router import cell_admin, directory
from server.settings import settings


def _row(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "cell": "later",
        "deployment_id": "deployment-later",
        "host": "later.example.test",
        "state": "serving",
        "mode": "enforced",
        "closed": True,
        "mutation_generation": UUID("c33e76ce-f023-4b45-92ea-2e9bfa008583"),
        "current_digest": "a" * 64,
        "next_digest": None,
        "administration": json.dumps(
            [
                {"purpose": "automation", "name": "automation-later", "thumbprint": "A" * 43},
                {"purpose": "recovery", "name": "recovery-later", "thumbprint": "B" * 43},
            ]
        ),
        "credential_sha256": hashlib.sha256(b"old").hexdigest(),
        "credential_next_sha256": None,
    }
    row.update(changes)
    return row


def test_census_includes_closed_later_cell_without_exposing_credentials() -> None:
    answer = cell_admin.census_targets([cell_admin.target(_row())])
    target = answer["cells"][0]
    assert target["cell"] == "later"
    assert target["origin"] == "https://later.example.test"
    assert target["mutation_generation"] == "c33e76ce-f023-4b45-92ea-2e9bfa008583"
    assert set(target) == {
        "cell",
        "deployment_id",
        "origin",
        "state",
        "mode",
        "mutation_generation",
        "configuration_digests",
        "automation",
        "recovery",
    }


@pytest.mark.parametrize(
    "metadata",
    [
        "[]",
        "{}",
        "[NaN, NaN]",
        "[null, null]",
        " " * 1025,
        '[{"purpose":"automation","purpose":"recovery"},{}]',
        json.dumps([{"purpose": "automation", "name": "one", "thumbprint": "A" * 43}] * 2),
    ],
)
def test_incomplete_or_ambiguous_public_metadata_refuses(metadata: str) -> None:
    with pytest.raises(cell_admin.InvalidAdministration):
        cell_admin.identity(_row(administration=metadata))


@pytest.mark.parametrize(
    "field,value",
    [
        ("state", "attaching"),
        ("mode", "recording"),
        ("host", "user@later.example.test"),
        ("host", "later.example.test/path"),
        ("host", "Later.example.test"),
        ("current_digest", None),
        ("next_digest", "oversized"),
        ("mutation_generation", 1),
    ],
)
def test_unsafe_or_incomplete_target_is_never_silently_omitted(field: str, value: Any) -> None:
    with pytest.raises(cell_admin.InvalidAdministration):
        cell_admin.census_targets([cell_admin.target(_row(**{field: value}))])


def test_distinct_cells_cannot_share_an_origin() -> None:
    with pytest.raises(cell_admin.InvalidAdministration):
        cell_admin.census_targets(
            [
                cell_admin.target(_row()),
                cell_admin.target(_row(cell="other", deployment_id="other-deployment")),
            ]
        )


@pytest.mark.asyncio
async def test_fresh_same_row_credentials_decide_every_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _row()
    reads: list[str] = []

    class Connection:
        async def fetchrow(self, _sql: str, name: str, **_options: Any) -> Any:
            reads.append(name)
            return dict(row) if name == row["cell"] else None

    @asynccontextmanager
    async def connection() -> Any:
        yield Connection()

    monkeypatch.setattr(directory, "_administration_read", connection)
    old, new = (hashlib.sha256(value).hexdigest() for value in (b"old", b"new"))
    answer = await directory.administration_identity("later", old)
    assert answer is not None and answer["automation"]["name"] == "automation-later"
    row["credential_sha256"] = new
    assert await directory.administration_identity("later", old) is None
    assert await directory.administration_identity("later", new) == answer
    assert await directory.administration_identity("another", new) is None
    row["credential_next_sha256"] = old
    assert await directory.administration_identity("later", old) == answer
    assert reads == ["later", "later", "later", "another", "later"]


@pytest.mark.asyncio
async def test_wrong_credential_cannot_probe_invalid_bot_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Connection:
        async def fetchrow(self, _sql: str, _name: str, **_options: Any) -> Any:
            return _row(administration="not public metadata")

    @asynccontextmanager
    async def connection() -> Any:
        yield Connection()

    monkeypatch.setattr(directory, "_administration_read", connection)
    assert await directory.administration_identity("later", "f" * 64) is None


@pytest.mark.parametrize("payload", [None, "界" * 400])
def test_oversize_projection_is_a_refusal_not_a_missing_target(payload: Any) -> None:
    with pytest.raises(cell_admin.InvalidAdministration):
        cell_admin.selected_record(payload)


@pytest.mark.asyncio
async def test_census_stops_reading_at_first_unsupported_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    visited: list[str] = []

    class Connection:
        async def cursor(self, _sql: str, **options: Any) -> Any:
            for name, state in [
                ("later", "serving"),
                ("other", "attaching"),
                ("unread", "serving"),
            ]:
                visited.append(name)
                record = _row(cell=name, deployment_id="deployment-" + name, state=state)
                record.pop("closed")
                record.pop("credential_sha256")
                record.pop("credential_next_sha256")
                record["mutation_generation"] = str(record["mutation_generation"])
                yield {"payload": json.dumps(record)}

    @asynccontextmanager
    async def connection() -> Any:
        yield Connection()

    monkeypatch.setattr(directory, "_administration_read", connection)
    with pytest.raises(cell_admin.InvalidAdministration):
        await directory.administration_cells()
    assert visited == ["later", "other"]


def test_operator_reads_over_many_cells_do_not_draw_on_the_lookup_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator = "lco_" + "7" * 128
    monkeypatch.setattr(
        settings, "router_operator_sha256", hashlib.sha256(operator.encode()).hexdigest()
    )
    monkeypatch.setattr(settings, "router_lookups_per_minute", 2)

    async def administration_cells(name: str | None = None) -> dict[str, Any]:
        return {"version": 1, "cell" if name else "cells": name or []}

    monkeypatch.setattr(directory, "administration_cells", administration_cells)
    client = TestClient(router_app.build_app(router_app.Router()))
    headers = {"Authorization": f"Bearer {operator}"}
    # One census and a point read per cell, for more cells than the lookup budget.
    paths = ["/cells/v1/operator/cells"]
    paths += [f"/cells/v1/operator/cells/cell-{i}/administration" for i in range(5)]
    assert [client.get(path, headers=headers).status_code for path in paths] == [200] * 6


def _identity_client(monkeypatch: pytest.MonkeyPatch, reads: list[str]) -> TestClient:
    hashes = {
        name: (hashlib.sha256(f"lcr_{name}".encode()).hexdigest(),) for name in ("alpha", "beta")
    }

    async def credentials() -> dict[str, tuple[str, ...]]:
        return hashes

    async def administration_identity(name: str, presented: str) -> dict[str, Any]:
        reads.append(name)
        return {"version": 1, "cell": name}

    monkeypatch.setattr(directory, "credentials", credentials)
    monkeypatch.setattr(directory, "administration_identity", administration_identity)
    monkeypatch.setattr(settings, "router_lookups_per_minute", 2)
    return TestClient(router_app.build_app(router_app.Router()))


def _identity(client: TestClient, name: str, token: str) -> int:
    path = f"/cells/v1/cells/{name}/administration"
    return client.get(path, headers={"Authorization": f"Bearer {token}"}).status_code


def test_a_wrong_credential_reads_nothing_and_spends_no_cell_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []
    client = _identity_client(monkeypatch, reads)
    assert [_identity(client, "alpha", "lcr_stranger") for _ in range(5)] == [401] * 5
    assert reads == []
    assert [_identity(client, "alpha", "lcr_alpha") for _ in range(3)] == [200, 200, 429]
    assert reads == ["alpha", "alpha"]


def test_one_cells_identity_limit_leaves_another_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []
    client = _identity_client(monkeypatch, reads)
    assert [_identity(client, "alpha", "lcr_alpha") for _ in range(3)] == [200, 200, 429]
    assert [_identity(client, "beta", "lcr_beta") for _ in range(2)] == [200, 200]
    assert reads == ["alpha", "alpha", "beta", "beta"]


def test_a_point_read_of_a_cell_the_directory_does_not_hold_is_no_such_cell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator = "lco_" + "7" * 128
    monkeypatch.setattr(
        settings, "router_operator_sha256", hashlib.sha256(operator.encode()).hexdigest()
    )

    class Connection:
        async def fetchrow(self, _sql: str, *args: Any, **options: Any) -> None:
            return None

    @asynccontextmanager
    async def connection() -> Any:
        yield Connection()

    monkeypatch.setattr(directory, "_administration_read", connection)
    client = TestClient(router_app.build_app(router_app.Router()))
    response = client.get(
        "/cells/v1/operator/cells/absent/administration",
        headers={"Authorization": f"Bearer {operator}"},
    )
    assert response.status_code == 404
    assert response.json()["code"] == "NO_SUCH_CELL"


def test_an_unprovisioned_cell_is_told_so_not_to_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _identity_client(monkeypatch, [])

    async def unprovisioned(name: str, presented: str) -> dict[str, Any]:
        return cell_admin.identity(_row(administration="[]"))

    monkeypatch.setattr(directory, "administration_identity", unprovisioned)
    answer = client.get(
        "/cells/v1/cells/alpha/administration", headers={"Authorization": "Bearer lcr_alpha"}
    )
    assert answer.status_code == 404
    assert answer.json()["code"] == "ADMINISTRATION_UNPROVISIONED"


def test_an_unprovisioned_cell_in_the_census_or_point_read_is_named_not_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator = "lco_" + "7" * 128
    monkeypatch.setattr(
        settings, "router_operator_sha256", hashlib.sha256(operator.encode()).hexdigest()
    )
    record = _row(administration="[]")
    for key in ("closed", "credential_sha256", "credential_next_sha256"):
        record.pop(key)
    record["mutation_generation"] = str(record["mutation_generation"])
    payload = {"payload": json.dumps(record)}

    class Connection:
        async def fetchrow(self, _sql: str, *args: Any, **options: Any) -> Any:
            return payload

        async def cursor(self, _sql: str, **options: Any) -> Any:
            yield payload

    @asynccontextmanager
    async def connection() -> Any:
        yield Connection()

    monkeypatch.setattr(directory, "_administration_read", connection)
    client = TestClient(router_app.build_app(router_app.Router()))
    headers = {"Authorization": f"Bearer {operator}"}
    for path in ["/cells/v1/operator/cells", "/cells/v1/operator/cells/later/administration"]:
        answer = client.get(path, headers=headers)
        assert answer.status_code == 404
        body = answer.json()
        assert (body["code"], body["cell"]) == ("ADMINISTRATION_UNPROVISIONED", "later")
        assert "loom cell automation" in body["error"]


@pytest.mark.parametrize("change", [{"state": "attaching"}, {"mode": "recording"}])
def test_an_unready_cell_without_identities_answers_unready_not_unprovisioned(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, str]
) -> None:
    """`loom cell automation` refuses a cell that is not serving and enforced, so such a cell
    is never told to run it."""
    operator = "lco_" + "7" * 128
    monkeypatch.setattr(
        settings, "router_operator_sha256", hashlib.sha256(operator.encode()).hexdigest()
    )
    record = _row(administration="[]", **change)
    for key in ("closed", "credential_sha256", "credential_next_sha256"):
        record.pop(key)
    record["mutation_generation"] = str(record["mutation_generation"])
    payload = {"payload": json.dumps(record)}

    class Connection:
        async def fetchrow(self, _sql: str, *args: Any, **options: Any) -> Any:
            return payload

        async def cursor(self, _sql: str, **options: Any) -> Any:
            yield payload

    @asynccontextmanager
    async def connection() -> Any:
        yield Connection()

    monkeypatch.setattr(directory, "_administration_read", connection)
    client = TestClient(router_app.build_app(router_app.Router()))
    headers = {"Authorization": f"Bearer {operator}"}
    for path in ["/cells/v1/operator/cells", "/cells/v1/operator/cells/later/administration"]:
        answer = client.get(path, headers=headers)
        assert answer.status_code == 409
        body = answer.json()
        assert (body["code"], body["cell"]) == ("CELL_NOT_READY", "later")
        assert "loom cell automation" not in body["error"]


@pytest.mark.parametrize("change", [{"state": "attaching"}, {"mode": "recording"}])
def test_an_unready_cell_reading_its_identity_answers_unavailable_not_unprovisioned(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, str]
) -> None:
    token = "lcr_later"
    digest = hashlib.sha256(token.encode()).hexdigest()
    row = _row(administration="[]", credential_sha256=digest, **change)

    async def credentials() -> dict[str, tuple[str, ...]]:
        return {"later": (digest,)}

    class Connection:
        async def fetchrow(self, sql: str, *args: Any, **options: Any) -> Any:
            # The readiness check reads these columns, so the statement selects them.
            selected = sql.split(" FROM ")[0]
            assert all(
                re.search(rf"\b{column}\b", selected) for column in ("host", "state", "mode")
            )
            return row

    @asynccontextmanager
    async def connection() -> Any:
        yield Connection()

    monkeypatch.setattr(directory, "credentials", credentials)
    monkeypatch.setattr(directory, "_administration_read", connection)
    client = TestClient(router_app.build_app(router_app.Router()))
    answer = client.get(
        "/cells/v1/cells/later/administration", headers={"Authorization": f"Bearer {token}"}
    )
    assert answer.status_code == 503
    assert answer.json()["error"] == "cell administration identity is unavailable"
