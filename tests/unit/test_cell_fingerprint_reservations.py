"""A cell reserves both accepted values against every other cell's values."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from server.core import cell, cell_identity


def _value(**fields: Any) -> dict[str, Any]:
    return cell.as_value(deepcopy(cell.DEFAULTS) | fields)


@pytest.mark.parametrize(
    "left,right,reason",
    [
        ({"bearer_issuers": ["issuer"]}, {"bearer_issuers": ["issuer"]}, "bearer"),
        (
            {"oidc_issuer": "https://login/", "oidc_client_id": "client"},
            {"oidc_issuer": "https://login", "oidc_client_id": "client"},
            "OIDC",
        ),
        ({"configured_orgs": ["same"]}, {"configured_orgs": ["same"]}, "configured"),
    ],
)
def test_conflicts_include_next_and_both_directions(
    left: dict[str, Any], right: dict[str, Any], reason: str
) -> None:
    from server.router.fingerprints import reservation_refusal

    assert reason in reservation_refusal([_value(), _value(**left)], [_value(**right)])
    assert reason in reservation_refusal([_value(**left)], [_value(), _value(**right)])
    assert reason in reservation_refusal([_value(**right)], [_value(**left)])


def test_configured_orgs_are_literal_and_empty_oidc_pair_is_unreserved() -> None:
    from server.router.fingerprints import reservation_refusal

    assert (
        reservation_refusal(
            [_value(configured_orgs=["team*"])], [_value(configured_orgs=["teams"])]
        )
        == ""
    )
    assert reservation_refusal([_value(oidc_issuer="issuer")], [_value(oidc_issuer="issuer")]) == ""
    assert (
        reservation_refusal([_value(oidc_client_id="client")], [_value(oidc_client_id="client")])
        == ""
    )


@pytest.mark.parametrize(
    "value",
    [
        {"v": True, "fields": {}},
        {"v": 99, "fields": {}},
        {"v": 1, "fields": {"scim": 0}},
        {"v": 1, "fields": {"bearer_issuers": "issuer"}},
        {"v": 1, "fields": {"configured_orgs": ["*"]}},
        {"v": 1, "fields": {"configured_orgs": ["-"]}},
        {"v": 1, "fields": {"configured_orgs": [""]}},
        {"v": 1, "fields": {"configured_orgs": ["x" * (cell.ORG_MAX_BYTES + 1)]}},
        {"v": 1, "fields": {"public_host": "bad\0host"}},
        {"v": 1, "fields": {"future": {"nested": "\ud800"}}},
        {"v": 1, "fields": {"future": float("nan")}},
        {"v": 1, "fields": {"future": ("hidden\0text",)}},
        {"v": 1, "fields": {"future": {1: "non-string key"}}},
    ],
)
def test_unreadable_reservations_refuse_on_either_side(value: Any) -> None:
    from server.router.fingerprints import reservation_refusal

    assert "unreadable" in reservation_refusal([_value()], [value])
    assert "unreadable" in reservation_refusal([value], [_value()])


def test_cells_that_accept_one_end_user_issuer_reserve_nothing_of_it() -> None:
    """A fingerprint lists no end-user issuer and no end-user org: one platform issuer may
    serve orgs on every cell. A value of the build before this one listed both, and stays
    readable here; its end-user orgs reserve nothing, its bearer issuers still do."""
    from server.router.fingerprints import readable, reservation_refusal

    config = cell.settings.model_copy(
        update={
            "jwt_issuer": "https://cell-a.example",
            "jwt_trusted_issuers": "",
            "jwt_end_user_issuers_json": '{"chat-app": {"orgs": ["acme*"], "keys": {"k": "p"}}}',
        }
    )
    fields = cell.fingerprint_for(config, "", set())
    assert fields["bearer_issuers"] == ["https://cell-a.example"]
    assert "end_user_orgs" not in fields and "end_user_orgs" not in cell.DEFAULTS
    a, b = _value(bearer_issuers=["https://cell-a"]), _value(bearer_issuers=["https://cell-b"])
    assert reservation_refusal([a], [b]) == ""
    earlier_a = _value(bearer_issuers=["https://cell-a", "chat-app"], end_user_orgs=["acme*"])
    earlier_b = _value(bearer_issuers=["https://cell-b", "chat-app"], end_user_orgs=["acme-2"])
    assert readable(earlier_a) and readable(_value(end_user_orgs=["*"]))
    assert "bearer" in reservation_refusal([earlier_a, a], [earlier_b, b])
    assert reservation_refusal([a], [earlier_b, b]) == ""
    patterns = [_value(end_user_orgs=["acme*"])], [_value(end_user_orgs=["acme"])]
    assert reservation_refusal(*patterns) == ""


def test_known_defaults_and_unknown_fields_survive_validation() -> None:
    from server.router.fingerprints import reservation_refusal

    old = {"v": 1, "fields": {}}
    newer = {"v": 1, "fields": {"future": {"items": [1, True, None]}}}
    before = deepcopy(newer)
    assert reservation_refusal([old], [newer]) == ""
    assert newer == before


def test_cycle_and_non_json_unknowns_fail_closed() -> None:
    from server.router.fingerprints import reservation_refusal

    cyclic = _value()
    cyclic["fields"]["future"] = cyclic
    assert "unreadable" in reservation_refusal([_value()], [cyclic])
    assert "unreadable" in reservation_refusal([_value()], [_value(future=object())])


def test_candidate_fits_a_live_placement_with_the_largest_org() -> None:
    import json

    from server.router.fingerprints import placement_refusal
    from server.router.limits import MAX_BODY_BYTES

    deployment = "11111111-1111-4111-8111-111111111111"
    value = _value(future="", deployment_id=deployment)
    overhead = max(
        len(json.dumps({"org": "", "cell": "first", "fingerprint": value})),
        len(json.dumps({"org": "", "deployment_id": deployment, "fingerprint": value})),
    )
    room = MAX_BODY_BYTES - overhead - 6 * cell.ORG_MAX_BYTES
    value["fields"]["future"] = "x" * room
    assert placement_refusal("first", "candidate", value) == ""
    value["fields"]["future"] += "x"
    reason = placement_refusal("first", "candidate", value)
    assert "future" in reason
    assert "x" * 20 not in reason


def test_live_size_cannot_admit_an_oversized_operator_placement() -> None:
    import json

    import httpx

    from server.router.fingerprints import placement_refusal, readable
    from server.router.limits import MAX_BODY_BYTES

    deployment = "11111111-1111-4111-8111-111111111111"
    value = _value(deployment_id=deployment, oidc_client_id="")
    live = {"org": "", "cell": "a", "fingerprint": value}
    room = MAX_BODY_BYTES - len(json.dumps(live)) - 6 * cell.ORG_MAX_BYTES
    value["fields"]["oidc_client_id"] = "x" * room
    org = "\x01" * cell.ORG_MAX_BYTES
    assert cell.named_org(org) == org and readable(value)
    live["org"] = org
    operator = {"org": org, "deployment_id": deployment, "fingerprint": value}
    assert (
        len(httpx.Request("POST", "http://router.example.test", json=live).content)
        <= MAX_BODY_BYTES
    )
    assert (
        len(httpx.Request("POST", "http://router.example.test", json=operator).content)
        > MAX_BODY_BYTES
    )
    assert "placement body" in placement_refusal("a", "candidate", value)


@pytest.mark.parametrize(
    "cell_name,deployment",
    [("a", "11111111-1111-4111-8111-111111111111"), ("a" * 32, "d")],
)
def test_both_placement_envelopes_fit_the_accepted_boundary(cell_name, deployment) -> None:
    import json

    import httpx

    from server.router.fingerprints import placement_refusal, readable
    from server.router.limits import MAX_BODY_BYTES

    value = _value(deployment_id=deployment, oidc_client_id="")
    bodies = [
        {"org": "", "cell": cell_name, "fingerprint": value},
        {"org": "", "deployment_id": deployment, "fingerprint": value},
    ]
    room = MAX_BODY_BYTES - max(len(json.dumps(body)) for body in bodies) - 6 * cell.ORG_MAX_BYTES
    value["fields"]["oidc_client_id"] = "x" * room
    org = "\x01" * cell.ORG_MAX_BYTES
    assert (
        cell.named_org(org) == org and readable(value) and cell_identity.NAME.fullmatch(cell_name)
    )
    for body in bodies:
        body["org"] = org
        assert (
            len(httpx.Request("POST", "http://router.example.test", json=body).content)
            <= MAX_BODY_BYTES
        )
    assert placement_refusal(cell_name, "candidate", value) == ""


def test_org_change_refusal_compares_each_values_own_set() -> None:
    from server.router.fingerprints import org_change_refusal

    ab, ba = _value(configured_orgs=["a", "b"]), _value(configured_orgs=["b", "a", "a"])
    assert org_change_refusal([ab, None, ba]) == ""  # order, duplicates and None ignored
    assert org_change_refusal([_value(), _value(configured_orgs=[])]) == ""
    assert org_change_refusal([ab, _value(configured_orgs=["a"])])
    assert org_change_refusal([_value(), _value(configured_orgs=["a"])])


def test_an_unchanged_configuration_matches_a_value_with_no_org_host_suffix() -> None:
    """The field was added under the same version: a value an older build stored matches
    a process with org hosts off, and not one that takes them."""
    from server.core import cell

    mine = {**cell.DEFAULTS, "public_host": "first.example.test"}
    stored = cell.as_value({k: v for k, v in mine.items() if k != "org_host_suffix"})
    assert cell.matches(mine, stored)
    assert not cell.matches({**mine, "org_host_suffix": "orgs.example.test"}, stored)


def test_the_router_takes_only_its_own_org_host_suffix() -> None:
    from server.core import cell
    from server.router import fingerprints

    def with_suffix(suffix: str) -> dict:
        return cell.as_value({**cell.DEFAULTS, "org_host_suffix": suffix})

    assert fingerprints.suffix_refusal([with_suffix(""), None], "orgs.example.test") == ""
    assert (
        fingerprints.suffix_refusal([with_suffix("orgs.example.test")], "orgs.example.test") == ""
    )
    assert "not the router's" in fingerprints.suffix_refusal(
        [with_suffix("other.example.test")], "orgs.example.test"
    )
    assert "not the router's" in fingerprints.suffix_refusal([with_suffix("orgs.example.test")], "")
    # A value the directory holds already is not refused, and a new value carries the
    # router's suffix or none, so a cell whose suffix the router changed or cleared can
    # still drop it.
    taken = with_suffix("orgs.example.test")
    for router in ("", "other.example.test"):
        assert fingerprints.suffix_refusal([taken, with_suffix("")], router, held=[taken]) == ""
        assert fingerprints.suffix_refusal([taken], router, held=[None, taken]) == ""
        assert "not the router's" in fingerprints.suffix_refusal(
            [taken, with_suffix("new.example.test")], router, held=[taken]
        )
    # A cell that has not taken the suffix updates anything else whatever the router's is.
    assert (
        fingerprints.suffix_refusal([cell.as_value(dict(cell.DEFAULTS))], "orgs.example.test") == ""
    )
