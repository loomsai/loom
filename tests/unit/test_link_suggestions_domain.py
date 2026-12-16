"""A suggestion's identity is a hash of its namespace and pair, with neither owner nor text;
its wire id is the hash's first 16 hex; its content hash moves with what a reviewer reads;
and every state of it leaves storage within a bounded time that no new version brings
forward."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from typing import Any, get_args

import pytest

from server.memory.domain import link_suggestions as ls

NOW = datetime(2026, 12, 1, 12, 0, 0)
EXPIRES = NOW + ls.EXPIRY
STATES = get_args(ls.SuggestionState)


def _sha256_json(parts: list[str]) -> str:
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def test_fingerprint_link_is_the_hld_hash() -> None:
    fp = ls.fingerprint_link("o", "n", "hyp:a", "supports", "dec:b")
    assert fp == _sha256_json(["o", "n", "link", "hyp:a", "supports", "dec:b"])
    assert fp != ls.fingerprint_link("o", "n", "dec:b", "supports", "hyp:a")
    assert fp != ls.fingerprint_link("o", "m", "hyp:a", "supports", "dec:b")
    # A key may hold the characters that would separate the parts of a joined string.
    joined = ls.fingerprint_link("o", "n", "a|depends_on|b", "supports", "c")
    assert joined != ls.fingerprint_link("o", "n", "a", "depends_on", "b|supports|c")


def test_fingerprint_kind_is_the_hld_hash() -> None:
    fp = ls.fingerprint_kind("o", "n", "ledger_rows", "hypothesis")
    assert fp == _sha256_json(["o", "n", "kind", "ledger_rows", "hypothesis"])
    assert fp != ls.fingerprint_kind("o", "n", "ledger_rows", "experiment")


def test_wire_id_is_16_hex() -> None:
    fp = ls.fingerprint_kind("o", "n", "k", "requirement")
    assert ls.wire_id(fp) == fp[:16]
    assert len(ls.wire_id(fp)) == ls.WIRE_ID_HEX == 16
    int(ls.wire_id(fp), 16)


@pytest.mark.parametrize("state", STATES)
def test_retain_until_by_state(state: Any) -> None:
    got = ls.retain_until(state, expires_at=EXPIRES, now=NOW, previous=None)
    if state == "pending":
        assert got == EXPIRES + timedelta(days=7)
    else:
        assert got == NOW + timedelta(days=30)


def test_retain_until_never_decreases() -> None:
    later = NOW + timedelta(days=60)
    # A decision made soon after a refresh that pushed the expiry out keeps the later time.
    assert ls.retain_until("accepted", expires_at=EXPIRES, now=NOW, previous=later) == later
    earlier = NOW - timedelta(days=60)
    assert ls.retain_until("pending", expires_at=EXPIRES, now=NOW, previous=earlier) == (
        EXPIRES + ls.PENDING_TAIL
    )


@pytest.mark.parametrize("state", STATES)
def test_retain_until_is_bounded(state: Any) -> None:
    """A version kept from a past one keeps at most that one's bound; from its own state,
    a pending suggestion leaves within 8 days of expiry and any other within 31 of now."""
    far = NOW + timedelta(days=3650)
    expires = far + ls.EXPIRY
    previous = ls.retain_until(state, expires_at=expires, now=far, previous=None)
    got = ls.retain_until(state, expires_at=expires, now=far, previous=previous)
    bound = expires + timedelta(days=8) if state == "pending" else far + timedelta(days=31)
    assert got < bound


def _row(**over: Any) -> dict[str, Any]:
    return {
        "type": "link",
        "memory_key": "hyp:a",
        "memory_sha256": "a" * 64,
        "suggested_kind": "",
        "suggested_status": "",
        "relation": "supports",
        "from_key": "hyp:a",
        "to_key": "dec:b",
        "target_sha256": "b" * 64,
        "reason": "the run backs it",
        "quote": "p99 fell to 20 ms",
        # not read by a reviewer: no part of the hash
        "state": "pending",
        "owners": ["human:ana"],
        **over,
    }


def test_content_sha256_changes_with_reason_and_quote() -> None:
    base = ls.content_sha256(_row())
    assert ls.content_sha256(_row()) == base
    assert ls.content_sha256(_row(reason="another reason")) != base
    assert ls.content_sha256(_row(quote="another quote")) != base
    assert ls.content_sha256(_row(target_sha256="c" * 64)) != base
    assert ls.content_sha256(_row(state="rejected", owners=["human:bo"])) == base
