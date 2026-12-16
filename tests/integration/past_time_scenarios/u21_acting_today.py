"""U21, acting today: a read at another time is authorized as of now, and a write to
a past span is refused where a write to the head is."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from tests.integration._resources import ch_client_from_env
from tests.integration.past_time_scenarios._harness import (
    Place,
    Scenario,
    Store,
    World,
    said,
    stable,
)

KEY, HIGH, LOCKED = "pier-rota", "vault-card", "frozen-tariff"
V1 = "the pier rota changes on the first of the month"
LOW = "the vault card is kept by the harbour master"
SECRET = "the vault card number is 4111 1111 1111 1111"
TARIFF = "the mooring tariff is nine euros a metre"
REVOKED, GRANTED = "u21-revoked", "u21-granted"


def _member(store: Store, place: Place, subject: str) -> str:
    """A token whose own namespace is another one: it reads this one only by a grant."""
    return store.token_for(subject, namespaces=[f"{place.namespace}-home"], roles=["writer"])


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    ns = place.namespace
    await store.ok("namespace.register", namespace=ns, owner_email="owner@loom.test")
    first = await store.set(place, KEY, V1)
    low = await store.set(place, HIGH, LOW)
    await store.set(place, HIGH, SECRET, sensitivity="high")
    tariff = await store.set(place, LOCKED, TARIFF, valid_at=store.at(-50))
    await store.ok("grants.create", namespace=ns, subject=REVOKED, role="viewer")
    marker = await store.set(place, "marker", "the grant window closes after this line")
    await store.ok("grants.revoke", namespace=ns, subject=REVOKED)
    await store.ok("grants.create", namespace=ns, subject=GRANTED, role="viewer")
    await store.ok("memory.lock", **store.key(place, LOCKED), reason="frozen for the audit")
    return {
        "k": marker["recorded_at"],
        "k_low": low["recorded_at"],
        "id": first["memory_id"],
        "locked_id": tariff["memory_id"],
    }


def _audited(org: str) -> int:
    client = ch_client_from_env()
    try:
        client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
        rows = client.query(
            "SELECT count() FROM loom.audit_log WHERE org = {org:String}"
            " AND event_type = 'memory.sensitive_read'",
            parameters={"org": org},
        ).result_rows
    finally:
        client.close()
    return int(rows[0][0])


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    k = {"known_as_of": facts["k"]}
    revoked, granted = _member(store, place, REVOKED), _member(store, place, GRANTED)
    # A grant revoked after K reads at K what it reads of a key that never existed.
    held = await store.post("memory.get", {**store.key(place, KEY), **k}, token=revoked)
    never = await store.post("memory.get", {**store.key(place, "never-held"), **k}, token=revoked)
    assert held.status_code == never.status_code and V1 not in held.text, held.text
    assert stable(held.json()) == stable(never.json()), (held.text, never.text)
    # A grant made after K reads at K.
    late = await store.get(place, KEY, None, facts["k"], token=granted)
    assert said(late) == V1, late
    # A key that ever held a `high` version is read as `high` at every record time.
    before = _audited(store.org)
    then = await store.get(place, HIGH, None, facts["k_low"])
    assert said(then) == LOW and then["sensitivity"] == "high", then
    for _ in range(50):
        if _audited(store.org) > before:
            break
        await asyncio.sleep(0.2)
    assert _audited(store.org) == before + 1, "a read of a high key at another time is audited"
    high_then = {**store.key(place, HIGH), "known_as_of": facts["k_low"]}
    today = await store.post("memory.get", store.key(place, HIGH), token=granted)
    past = await store.post("memory.get", high_then, token=granted)
    # The role a `high` key needs is checked as of now, whatever the version of then says.
    assert past.status_code == today.status_code, (past.text, today.text)
    if past.status_code == 200:
        assert (past.json().get("value") is None) == (today.json().get("value") is None)
    # A locked key refuses a correction of a past span as it refuses an edit.
    span = {"valid_from": store.at(-40), "valid_to": store.at(-30)}
    body = {"namespace": place.namespace, "user_id": place.user_id, "memory_key": LOCKED}
    amend = await store.refused("memory.amend", 423, "LOCKED", **body, value="other", **span)
    edit = await store.refused(
        "memory.update_by_id", 423, "LOCKED", memory_id=facts["locked_id"], value="other"
    )
    assert amend["lock_mode"] == edit["lock_mode"] == "read_only"
    return {}


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    revoked, granted = _member(store, place, REVOKED), _member(store, place, GRANTED)
    body = {"namespace": place.namespace, "user_id": place.user_id, "known_as_of": facts["k"]}
    held = await store.post("memory.search", {**body, "query": V1}, token=revoked)
    never = await store.post("memory.search", {**body, "query": "zinc"}, token=revoked)
    assert held.status_code == never.status_code and "pier rota" not in held.text, held.text
    found = await store.search(place, V1, None, facts["k"], token=granted)
    assert KEY in [hit["memory_key"] for hit in found["hits"]], found
    # A `high` key is never found by a search, at any record time.
    for query in (LOW, SECRET):
        hits = (await store.search(place, query, None, facts["k_low"]))["hits"]
        assert HIGH not in [hit["memory_key"] for hit in hits], hits
    return {}


SCENARIO = Scenario(
    id="U21",
    write=_write,
    checks={"exact": _exact, "search": _search},
)
