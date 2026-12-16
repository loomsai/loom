"""A collection's document rules over HTTP: a person who administers it sets them, an
agent cannot; a child created inside it starts with a copy, which holds against an agent's
write; a child that existed before is named in `children_without` until its own rules are
set; and its open drafts are counted for a person who publishes there, never a viewer."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

Call = Callable[..., httpx.Response]


def _caller(base: str, org: str, token: str) -> Call:
    """POST /v1/<op> as `token` in `org`; a 429 is the test's own pace, waited out."""

    def call(op: str, **body: Any) -> httpx.Response:
        for _ in range(30):
            r = httpx.post(
                f"{base}/v1/{op}",
                json={"org": org, **body},
                headers={"Authorization": f"Bearer {token}"},
                timeout=60,
            )
            if r.status_code != 429:
                return r
            time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
        return r

    return call


def _ok(r: httpx.Response) -> dict[str, Any]:
    assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
    return r.json()


def _people(base: str, mint: Any, org: str) -> tuple[Call, Call, Call]:
    """Dana, a person who creates the collections; ci-bot, an agent's service account;
    vic, a person granted viewer. Only a server that requires sign-in takes the rules."""
    if httpx.post(f"{base}/v1/collection.list", json={"org": org}, timeout=60).status_code != 401:
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    dana = mint(
        org=org, subject="dana", namespaces=["*"], roles=["admin"], is_service_account=False
    )
    bot = mint(org=org, subject="ci-bot", namespaces=["*"], roles=["admin"])
    vic = mint(org=org, subject="vic", namespaces=["*"], roles=["writer"], is_service_account=False)
    return _caller(base, org, dana), _caller(base, org, bot), _caller(base, org, vic)


def _rules(call: Call, namespace: str) -> dict[str, Any] | None:
    rows = _ok(call("collection.list"))["collections"]
    return next(r for r in rows if r["namespace"] == namespace)["document_rules"]


def test_rules_set_and_child_copy(control_plane_url: str, mint_test_token: Any) -> None:
    org = unique_org("colrules")
    dana, bot, vic = _people(control_plane_url, mint_test_token, org)
    parent, child = f"col-plans-{uuid.uuid4().hex[:6]}", f"col-q3-{uuid.uuid4().hex[:6]}"
    _ok(dana("collection.create", namespace=parent))

    answer = _ok(
        dana(
            "collection.document_rules_set",
            namespace=parent,
            document_review="agent_drafts",
            protected_prefixes=["rfc/"],
            document_auto_anchors=False,
        )
    )
    rules = answer["rules"]
    assert answer["namespace"] == parent and answer["children_without"] == []
    assert rules["document_review"] == "agent_drafts"
    assert rules["review_set_by"] == "human:dana" and rules["review_set_at"]
    assert rules["document_auto_anchors"] is False
    assert rules["auto_anchors_set_by"] == "human:dana" and rules["auto_anchors_set_at"]
    assert [(p["prefix"], p["set_by"]) for p in rules["protected_prefixes"]] == [
        ("rfc/", "human:dana")
    ]
    assert _rules(dana, parent) == rules

    # An agent that administers the collection is refused by name; nothing changes.
    _ok(dana("grants.create", namespace=parent, subject="ci-bot", role="admin"))
    refused = bot("collection.document_rules_set", namespace=parent, document_review="off")
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["reason"] == "person_only"
    # A namespace is refused: its rules go through namespace.register.
    other = dana("collection.document_rules_set", namespace="team", document_review="off")
    assert other.status_code in (403, 422), other.text
    assert _rules(dana, parent) == rules

    # A child another member creates inside it starts with a copy: every rule and who set
    # it are the parent's; the row is the creator's.
    _ok(dana("grants.create", namespace=parent, subject="vic", role="writer"))
    _ok(vic("collection.create", namespace=child, parent=parent))
    copied = _rules(dana, child)
    assert copied is not None
    own = ("namespace", "updated_by", "updated_at")
    assert {k: v for k, v in copied.items() if k not in own} == {
        k: v for k, v in rules.items() if k not in own
    }
    assert (copied["namespace"], copied["updated_by"]) == (child, "human:vic")

    # The copied prefix holds: an agent's create under it is refused, one outside it
    # is stored.
    _ok(dana("grants.create", namespace=child, subject="ci-bot", role="writer"))
    locked = bot("knowledge.upsert", namespace=child, source_uri="rfc/001.md", content="# RFC")
    assert locked.status_code == 423, locked.text
    assert locked.json()["detail"]["reason"] == "document_protected"
    _ok(bot("knowledge.upsert", namespace=child, source_uri="notes/a.md", content="# Notes"))


def test_existing_child_needs_apply_to_children(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("colrules")
    dana, _, _ = _people(control_plane_url, mint_test_token, org)
    top = f"col-arch-{uuid.uuid4().hex[:6]}"
    mid, low = f"col-adr-{uuid.uuid4().hex[:6]}", f"col-old-{uuid.uuid4().hex[:6]}"
    _ok(dana("collection.create", namespace=top))
    _ok(dana("collection.create", namespace=mid, parent=top))
    _ok(dana("collection.create", namespace=low, parent=mid))

    answer = _ok(dana("collection.document_rules_set", namespace=top, protected_prefixes=[""]))
    # The rules cover the collection alone: both children, at any depth, lack them.
    assert answer["children_without"] == [mid, low]
    assert _rules(dana, mid) is None and _rules(dana, low) is None

    # Applied to one child, which also holds a prefix of its own, only the other is
    # named: holding more lacks nothing, and a field the call did not set is not compared.
    _ok(dana("collection.document_rules_set", namespace=mid, protected_prefixes=["", "adr/"]))
    again = _ok(dana("collection.document_rules_set", namespace=top, protected_prefixes=[""]))
    assert again["children_without"] == [low]
    review = _ok(dana("collection.document_rules_set", namespace=top, document_review="off"))
    assert review["children_without"] == []
    assert [p["prefix"] for p in (_rules(dana, mid) or {})["protected_prefixes"]] == ["", "adr/"]

    # A call that sets nothing is refused.
    empty = dana("collection.document_rules_set", namespace=top)
    assert empty.status_code == 422, empty.text


def test_collection_draft_counted_for_publisher_not_viewer(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("colrules")
    dana, bot, vic = _people(control_plane_url, mint_test_token, org)
    col = f"col-runbooks-{uuid.uuid4().hex[:6]}"
    _ok(dana("collection.create", namespace=col))
    _ok(dana("grants.create", namespace=col, subject="ci-bot", role="writer"))
    _ok(dana("grants.create", namespace=col, subject="vic", role="viewer"))
    _ok(dana("knowledge.upsert", namespace=col, source_uri="deploy.md", content="# Deploy\n\nv1\n"))
    _ok(dana("collection.document_rules_set", namespace=col, document_review="agent_drafts"))
    held = _ok(
        bot("knowledge.upsert", namespace=col, source_uri="deploy.md", content="# Deploy\n\nv2\n")
    )
    assert held["outcome"] == "draft", held

    def row(call: Call, **ask: Any) -> dict[str, Any]:
        rows = _ok(call("namespace.list_mine", **ask))["rows"]
        return next(r for r in rows if r["namespace"] == col)

    counted = row(dana, include_review_counts=True)
    assert (counted["open_document_drafts"], counted["open_marks"]) == (1, 0)
    unasked = row(dana)
    assert unasked.get("open_document_drafts") is None and unasked.get("open_marks") is None
    seen = row(vic, include_review_counts=True)
    assert seen["role"] == "viewer"
    assert seen.get("open_document_drafts") is None and seen.get("open_marks") is None
