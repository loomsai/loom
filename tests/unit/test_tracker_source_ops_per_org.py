"""The `tracker.source.*` ops act on the caller's org's sources: another org may register a
source under a name this org's operator gave its own, and a source of another org answers
every op as an unknown name does."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

import server.tracker.app.registry_sources as rs
import server.tracker.domain.sources as qs
from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo, Role
from server.core.errors import ValidationError
from server.tracker.api.models import (
    TrackerContractInput,
    TrackerSourceCheckInput,
    TrackerSourceListInput,
    TrackerSourceNamespaceSpec,
    TrackerSourceRemoveInput,
    TrackerSourceRotateInput,
    TrackerSourceSetAudienceInput,
    TrackerSourceSetMappingInput,
)
from server.tracker.app.sources import (
    handle_tracker_contract,
    handle_tracker_source_add,
    handle_tracker_source_check,
    handle_tracker_source_list,
    handle_tracker_source_remove,
    handle_tracker_source_rotate,
    handle_tracker_source_set_audience,
    handle_tracker_source_set_mapping,
)
from tests.unit.test_tracker_source_add import ORG, _add_input, _cfg  # noqa: F401

OTHER = "acme"


def _admin_of(org: str) -> AuthInfo:
    return AuthInfo(
        subject="alice", org=org, namespaces=("x",), roles=(Role.ADMIN,), is_service_account=False
    )


def _in_org(org: str) -> Iterator[None]:
    token = current_auth_var.set(_admin_of(org))
    try:
        yield
    finally:
        current_auth_var.reset(token)


async def _register_in_other(name: str) -> Any:
    """`name` registered by an admin of OTHER, with one namespace of its own."""
    spec = TrackerSourceNamespaceSpec(namespace="tracker-acme", repos=["acme/widgets"])
    for _ in _in_org(OTHER):
        return await handle_tracker_source_add(_add_input(org=OTHER, name=name, namespaces=[spec]))


@pytest.mark.asyncio
async def test_another_org_registers_a_source_under_a_name_the_operator_gave_this_org(
    _cfg,  # noqa: F811
) -> None:
    out = await _register_in_other("qa")
    assert out.name == "qa" and out.contract["source"] == "qa"
    for _ in _in_org(OTHER):
        mine = await handle_tracker_source_list(TrackerSourceListInput(org=OTHER))
    (row,) = mine.sources
    assert (row["name"], row["origin"], row["host"]) == ("qa", "registry", "cs.clickhouse.cloud")
    assert [n["namespace"] for n in row["namespaces"]] == ["tracker-acme"]
    key = qs.registry_key(OTHER, "qa")
    assert qs.endpoint(key).org == OTHER and qs.credentials_for(key) == ("loom_ro", "s3cret")
    # the operator's `qa` of ORG is untouched, and its listing shows nothing of OTHER's
    assert qs.credentials_for("qa") == ("ro", "pw")
    theirs = await handle_tracker_source_list(TrackerSourceListInput(org=ORG))
    assert [(s["name"], s["origin"]) for s in theirs.sources] == [("qa", "config")]
    assert "cs.clickhouse.cloud" not in json.dumps(theirs.model_dump())
    assert "tracker-acme" not in json.dumps(theirs.model_dump())


@pytest.mark.asyncio
async def test_an_org_cannot_register_a_name_its_operator_gave_a_source(_cfg) -> None:  # noqa: F811
    with pytest.raises(ValidationError) as refused:
        await handle_tracker_source_add(_add_input(name="qa"))
    assert refused.value.to_detail()["code"] == "SOURCE_EXISTS"


@pytest.mark.asyncio
async def test_a_source_of_another_org_answers_as_an_unknown_name(_cfg) -> None:  # noqa: F811
    await _register_in_other("clickstack")
    registered = rs.find(OTHER, "clickstack")

    async def refusals(name: str) -> list[tuple[str, str]]:
        calls = (
            handle_tracker_source_check(TrackerSourceCheckInput(org=ORG, name=name)),
            handle_tracker_contract(TrackerContractInput(org=ORG, source=name)),
            handle_tracker_source_remove(
                TrackerSourceRemoveInput(org=ORG, name=name, confirm=name)
            ),
            handle_tracker_source_rotate(
                TrackerSourceRotateInput(org=ORG, name=name, user="u", password="p")
            ),
            handle_tracker_source_set_mapping(
                TrackerSourceSetMappingInput(org=ORG, name=name, mapping=None)
            ),
            handle_tracker_source_set_audience(
                TrackerSourceSetAudienceInput(org=ORG, name=name, namespace="tracker-acme")
            ),
        )
        out = []
        for call in calls:
            with pytest.raises(ValidationError) as refused:
                await call
            detail = refused.value.to_detail()
            out.append((detail["code"], detail["message"].replace(repr(name), "NAME")))
        return out

    assert await refusals("clickstack") == await refusals("nosuch")
    assert {code for code, _ in await refusals("clickstack")} == {"NOT_A_SOURCE"}
    # OTHER's row, its mapping and credential included, is as it was registered
    assert registered is not None and rs.find(OTHER, "clickstack") == registered
    assert qs.credential_configured(qs.registry_key(OTHER, "clickstack"))
