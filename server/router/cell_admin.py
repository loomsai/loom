"""Closed public identities used by serial cell administration."""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

from server.core.cell import normalise_host
from server.core.cell_identity import IDENTITY_BYTES, is_cell_name, is_text, is_thumbprint
from server.core.strict_json import decode_json
from server.router import fingerprints, routing

MAX_CELLS = 4096  # not a setting: coordinator and directory share one finite fleet protocol
MAX_CENSUS_BYTES = 4 * 1024 * 1024  # not a setting: the client refuses larger census documents


class InvalidAdministration(ValueError):
    """The directory does not hold a complete supported administration identity."""


class Unprovisioned(InvalidAdministration):
    """The cell's row holds no administration identities yet (`loom cell automation`)."""

    def __init__(self, cell: str = "") -> None:
        super().__init__("No administration identities are registered")
        self.cell = cell


class NotReady(InvalidAdministration):
    """The cell is not serving and enforced: a cell whose attach has not finished."""

    def __init__(self, cell: str) -> None:
        super().__init__("Cell is not ready for administration")
        self.cell = cell


def _text(value: Any, maximum: int) -> str:
    if not is_text(value, maximum):
        raise InvalidAdministration("Invalid administration identity")
    return value


def public_pair(raw: str) -> dict[str, dict[str, str]]:
    """Require two distinct public identities; empty or malformed metadata refuses."""
    _text(raw, 1024)
    try:
        entries = decode_json(raw)
    except ValueError as error:
        raise InvalidAdministration("Invalid administration metadata") from error
    if entries == []:
        raise Unprovisioned()
    if type(entries) is not list or len(entries) != 2:
        raise InvalidAdministration("Two administration identities are required")
    answer: dict[str, dict[str, str]] = {}
    for entry in entries:
        if type(entry) is not dict or entry.keys() != {"purpose", "name", "thumbprint"}:
            raise InvalidAdministration("Invalid administration metadata")
        purpose = entry["purpose"]
        if (
            type(purpose) is not str
            or purpose not in {"automation", "recovery"}
            or purpose in answer
        ):
            raise InvalidAdministration("Distinct administration purposes are required")
        name = _text(entry["name"], IDENTITY_BYTES)
        thumbprint = entry["thumbprint"]
        if not is_thumbprint(thumbprint):
            raise InvalidAdministration("Invalid public key thumbprint")
        answer[purpose] = {"name": name, "thumbprint": thumbprint}
    if any(answer["automation"][key] == answer["recovery"][key] for key in ("name", "thumbprint")):
        raise InvalidAdministration("Distinct administration identities are required")
    return answer


def identity(row: Any) -> dict[str, Any]:
    cell = row["cell"]
    if not is_cell_name(cell):
        raise InvalidAdministration("Invalid cell")
    deployment_id = _text(row["deployment_id"], IDENTITY_BYTES)
    try:
        pair = public_pair(row["administration"])
    except Unprovisioned:
        raise Unprovisioned(cell) from None
    return {"version": 1, "cell": cell, "deployment_id": deployment_id, **pair}


def selected_record(raw: Any) -> dict[str, Any]:
    """The directory projects at most one KiB before the driver receives a row."""
    if type(raw) is not str or len(raw.encode("utf-8")) > 1024:
        raise InvalidAdministration("Administration projection is oversized")
    try:
        row = decode_json(raw)
    except ValueError as error:
        raise InvalidAdministration("Invalid administration projection") from error
    if type(row) is not dict or row.keys() != {
        "cell",
        "deployment_id",
        "administration",
        "host",
        "state",
        "mode",
        "mutation_generation",
        "current_digest",
        "next_digest",
    }:
        raise InvalidAdministration("Invalid administration projection")
    return row


def provisioning_refusal(row: Any) -> str:
    """Why `loom cell automation` may not provision this row ('' when it may): a serving,
    enforced cell, or a prepared later cell whose attach has not begun (`attaching` with no
    placements, enforced), with a complete registration whose addresses and fingerprints
    match."""
    if row.get("mode") != "enforced":
        return "automation provisioning requires enforced mode"
    if row.get("state") == "serving":
        return ""
    if (
        row.get("state") != "attaching"
        or row.get("is_first") is not False
        or "attach_started_at" not in row
        or row["attach_started_at"] is not None
        or type(row.get("placed_orgs")) is not int
        or row["placed_orgs"] != 0
    ):
        return "automation provisioning requires a serving or prepared later cell"
    try:
        host = _text(row["host"], 512)
        if not is_cell_name(row["cell"]):
            return "prepared cell registration is incomplete"
        _text(row["deployment_id"], IDENTITY_BYTES)
        for name in ("upstream_url", "probe_url"):
            value = row[name]
            if not is_text(value, 2048) or routing.cell_address(value) != value:
                return "prepared cell addresses are incomplete"
        if normalise_host(host) != host or row["upstream_url"] == row["probe_url"]:
            return "prepared cell addresses are incomplete"
        # The rule the later pair passed at registration.
        return fingerprints.later_pair_refusal(row)
    except (KeyError, TypeError, InvalidAdministration):
        return "prepared cell registration is incomplete"


def ready_host(row: Any) -> str:
    """The host of a serving, enforced cell. Checked before `identity`, so a cell that is
    not ready is never told to run `loom cell automation`."""
    host = _text(row["host"], 512)
    if normalise_host(host) != host or not is_cell_name(row["cell"]):
        raise InvalidAdministration("Invalid administration identity")
    if row["state"] != "serving" or row["mode"] != "enforced":
        raise NotReady(row["cell"])
    return host


def target(row: Any) -> dict[str, Any]:
    host = ready_host(row)
    public = identity(row)
    generation = str(row["mutation_generation"])
    try:
        if str(UUID(generation)) != generation:
            raise ValueError
    except ValueError as error:
        raise InvalidAdministration("Invalid cell generation") from error
    digests = [row["current_digest"]]
    if row["next_digest"] is not None:
        digests.append(row["next_digest"])
    if any(
        type(item) is not str or re.fullmatch(r"[0-9a-f]{64}", item) is None for item in digests
    ):
        raise InvalidAdministration("Missing configuration identity")
    answer = {key: value for key, value in public.items() if key != "version"}
    answer.update(
        origin="https://" + host,
        state="serving",
        mode="enforced",
        mutation_generation=generation,
        configuration_digests=sorted(set(digests)),
    )
    if len(json.dumps(answer, ensure_ascii=True, separators=(",", ":")).encode()) > 1024:
        raise InvalidAdministration("Administration identity is too large")
    return answer


def census_targets(cells: list[dict[str, Any]]) -> dict[str, Any]:
    if not 1 <= len(cells) <= MAX_CELLS:
        raise InvalidAdministration("Administration census is empty or too large")
    for key in ("cell", "deployment_id", "origin"):
        if len({row[key] for row in cells}) != len(cells):
            raise InvalidAdministration("Administration identities must be distinct")
    answer = {"version": 1, "cells": cells}
    if (
        len(json.dumps(answer, ensure_ascii=True, separators=(",", ":")).encode())
        > MAX_CENSUS_BYTES
    ):
        raise InvalidAdministration("Administration census is too large")
    return answer
