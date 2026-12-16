"""Provider proof is checked over raw bytes and the signed provider scope, and a
proven delivery requests a sync unless its type is on its provider's deny-list."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain import source_push as push

# One delivery per event, in the shape its provider's webhook documentation publishes,
# cut to the fields the proof and the relevance rule read.
DELIVERIES: dict[str, list[dict[str, Any]]] = json.loads(
    (Path(__file__).parent / "fixtures" / "source_push_deliveries.json").read_text(encoding="utf-8")
)
_CASES = [(provider, d) for provider, found in DELIVERIES.items() for d in found]
_DENIED = [case for case in _CASES if not case[1]["relevant"]]


def _event(case: tuple[str, dict[str, Any]]) -> str:
    provider, delivery = case
    if provider == "gdrive":
        return f"gdrive:{delivery['headers']['X-Goog-Resource-State']}"
    body = delivery["body"]
    return ":".join(str(part) for part in (provider, body["type"], body.get("action")) if part)


def signed(body: dict[str, object], *, prefix: str = "") -> tuple[bytes, str]:
    raw = json.dumps(body, indent=2).encode()
    return raw, prefix + hmac.new(b"secret", raw, hashlib.sha256).hexdigest()


def _drive(delivery: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    """The delivery's headers as the route passes them, and the channel they prove."""
    headers = {name.lower(): value for name, value in delivery["headers"].items()}
    channel = {
        "id": headers["x-goog-channel-id"],
        "token": headers["x-goog-channel-token"],
        "resource_id": headers["x-goog-resource-id"],
        "expiration": 1100,
    }
    return headers, channel


def _proven(provider: str, delivery: dict[str, Any]) -> bool:
    """Whether the delivery, signed with the test secret, requests a sync."""
    if provider == "gdrive":
        headers, channel = _drive(delivery)
        return push.verify_drive(headers, [channel], now=1000)
    body = delivery["body"]
    if provider == "linear":
        raw, signature = signed(body)
        return push.verify_linear(
            raw, signature, "secret", body["organizationId"], now=body["webhookTimestamp"] / 1000
        )
    raw, signature = signed(body, prefix="sha256=")
    return push.verify_notion(raw, signature, "secret", body["workspace_id"])


@pytest.mark.parametrize("case", _CASES, ids=_event)
def test_every_fixture_delivery_is_classified_with_a_reason(
    case: tuple[str, dict[str, Any]],
) -> None:
    provider, delivery = case
    assert delivery["why"].strip()
    assert _proven(provider, delivery) is delivery["relevant"]


def test_no_type_is_denied_without_a_delivery_in_the_fixture() -> None:
    assert set(push.IRRELEVANT_TYPES) == {"linear", "notion"}
    for provider, denied in push.IRRELEVANT_TYPES.items():
        recorded = {d["body"]["type"] for d in DELIVERIES[provider] if not d["relevant"]}
        assert recorded == denied


@pytest.mark.parametrize(
    "kind", ["Initiative", "issue", "comment", "", None, 7, ["Issue"], {"type": "Issue"}]
)
def test_an_unknown_delivery_type_is_relevant(kind: object) -> None:
    raw, signature = signed({"organizationId": "org", "webhookTimestamp": 1_000_000, "type": kind})
    assert push.verify_linear(raw, signature, "secret", "org", now=1000) is True
    raw, signature = signed({"workspace_id": "space", "type": kind}, prefix="sha256=")
    assert push.verify_notion(raw, signature, "secret", "space") is True


@pytest.mark.parametrize("case", _DENIED, ids=_event)
def test_a_denied_type_is_refused_when_its_proof_fails(case: tuple[str, dict[str, Any]]) -> None:
    provider, delivery = case
    if provider == "gdrive":
        headers, channel = _drive(delivery)
        with pytest.raises(push.DeliveryRefused):
            push.verify_drive({**headers, "x-goog-channel-token": "other"}, [channel], now=1000)
        return
    body = delivery["body"]
    if provider == "linear":
        raw, signature = signed(body)
        sent = body["webhookTimestamp"] / 1000
        for proof, organization, now in (
            ("0" * 64, body["organizationId"], sent),
            (signature, "other", sent),
            (signature, body["organizationId"], sent + 61),
        ):
            with pytest.raises(push.DeliveryRefused):
                push.verify_linear(raw, proof, "secret", organization, now=now)
        return
    raw, signature = signed(body, prefix="sha256=")
    for proof, workspace in (("sha256=" + "0" * 64, body["workspace_id"]), (signature, "other")):
        with pytest.raises(push.DeliveryRefused):
            push.verify_notion(raw, proof, "secret", workspace)


def test_linear_requires_signed_timestamp_and_organization() -> None:
    raw, signature = signed({"organizationId": "org", "webhookTimestamp": 1_000_000})
    assert push.verify_linear(raw, signature, "secret", "org", now=1000) is True
    for kwargs in (
        {"now": 1061, "organization_id": "org"},
        {"now": 1000, "organization_id": "other"},
    ):
        with pytest.raises(push.DeliveryRefused):
            push.verify_linear(raw, signature, "secret", **kwargs)
    with pytest.raises(push.DeliveryRefused):
        push.verify_linear(raw + b" ", signature, "secret", "org", now=1000)


@pytest.mark.parametrize("stamp", [True, "1000000", None, float("nan"), float("inf"), 10**1000])
def test_linear_refuses_invalid_signed_clock(stamp: object) -> None:
    raw, signature = signed({"organizationId": "org", "webhookTimestamp": stamp})
    with pytest.raises(push.DeliveryRefused):
        push.verify_linear(raw, signature, "secret", "org", now=1000)


def test_notion_checks_raw_body_workspace_and_prefix() -> None:
    raw, signature = signed({"workspace_id": "space"}, prefix="sha256=")
    assert push.verify_notion(raw, signature, "secret", "space") is True
    for body, proof, workspace in (
        (raw + b" ", signature, "space"),
        (raw, signature[7:], "space"),
        (raw, signature, "other"),
    ):
        with pytest.raises(push.DeliveryRefused):
            push.verify_notion(body, proof, "secret", workspace)


def test_drive_requires_whole_active_channel_binding() -> None:
    channel = {"id": "id", "token": "secret", "resource_id": "resource", "expiration": 1100}
    headers = {
        "x-goog-channel-id": "id",
        "x-goog-channel-token": "secret",
        "x-goog-resource-id": "resource",
        "x-goog-resource-state": "change",
    }
    assert push.verify_drive(headers, [channel], now=1000)
    assert not push.verify_drive({**headers, "x-goog-resource-state": "sync"}, [channel], now=1000)
    for key in headers:
        with pytest.raises(push.DeliveryRefused):
            push.verify_drive({**headers, key: "wrong"}, [channel], now=1000)
    with pytest.raises(push.DeliveryRefused):
        push.verify_drive(headers, [channel], now=1100)


def test_fingerprint_ignores_mapping_order_but_binds_credentials_and_items() -> None:
    kwargs = {"credential": "key", "items": [{"id": "one", "type": "file"}], "config": {}}
    first = push.fingerprint(**kwargs)
    assert first == push.fingerprint(**{**kwargs, "items": [{"type": "file", "id": "one"}]})
    assert first != push.fingerprint(**{**kwargs, "credential": "other"})
    assert first != push.fingerprint(**{**kwargs, "items": []})
