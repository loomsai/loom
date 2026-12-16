"""U22, removed content does not return: an expiry, a delete, a redaction, an erased
user and an erased namespace, each read at a record time before it."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.integration.past_time_scenarios._harness import (
    AGENT,
    Place,
    Scenario,
    Store,
    World,
    said,
    stable,
)

EXPIRED, DELETED, REDACTED, ERASED = "canary-token", "vault-phrase", "pager-number", "home-town"
# Each text ends in a word no query holds, so an answer that carries it has leaked it.
TEXTS = {
    EXPIRED: (
        "the canary token rotates weekly as mango",
        "the canary token rotates daily as nectarine",
    ),
    DELETED: (
        "the vault phrase for the archive is quince",
        "the vault phrase for the archive is rhubarb",
    ),
    REDACTED: ("the pager number of the duty officer is 5550100", "the pager number is unlisted"),
    ERASED: ("the home town of the pilot is Evora", "the home town of the pilot is Tavira"),
}
QUERIES = {
    EXPIRED: "the canary token rotates",
    DELETED: "the vault phrase for the archive",
    REDACTED: "the pager number of the duty officer",
    ERASED: "the home town of the pilot",
}
GONE = ("quince", "rhubarb", "5550100", "Evora", "Tavira", "Lagos", "Silves")
NAMESPACE_KEYS = {
    "quay-light": "the quay light keeper lives in Lagos",
    "buoy-paint": "the buoy paint is stored in Silves",
}


def _erased_user(place: Place) -> Place:
    return Place(place.namespace, f"{place.user_id}-erased")


def _erased_namespace(place: Place) -> Place:
    return Place(f"{place.namespace}-gone", place.user_id)


async def _write(store: Store, place: Place, order: Sequence[int]) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    for key in (EXPIRED, DELETED, REDACTED):
        first = await store.set(place, key, TEXTS[key][0])
        ttl = {"ttl_seconds": 1} if key == EXPIRED else {}
        second = await store.set(place, key, TEXTS[key][1], **ttl)
        facts[key] = {"id": first["memory_id"], "v1": first, "v2": second}
    user = _erased_user(place)
    first = await store.set(user, ERASED, TEXTS[ERASED][0])
    second = await store.set(user, ERASED, TEXTS[ERASED][1])
    facts[ERASED] = {"v1": first, "v2": second}
    run = await store.ok("run.begin", namespace=place.namespace, agent=AGENT, goal="plan a flight")
    read = await store.post(
        "memory.get", store.key(user, ERASED), headers={"X-Loom-Run-Id": run["run_id"]}
    )
    assert read.status_code == 200 and read.json()["found"], read.text
    await store.ok(
        "run.complete", namespace=place.namespace, run_id=run["run_id"], status="completed"
    )
    gone = _erased_namespace(place)
    last = None
    for key, text in NAMESPACE_KEYS.items():
        last = await store.set(gone, key, text)
    assert last is not None
    await store.ok("memory.delete", **store.key(place, DELETED))
    redact = {"memory_id": facts[REDACTED]["id"], "version": facts[REDACTED]["v1"]["version"]}
    await store.ok("memory.redact", **redact, reason="leak")
    request = {"requester": "privacy@loom.test"}
    await store.ok("erasure.request", scope_type="user_id", scope_value=user.user_id, **request)
    await store.ok("erasure.request", scope_type="namespace", scope_value=gone.namespace, **request)
    return {**facts, "run_id": run["run_id"], "k_gone": last["recorded_at"]}


async def _same_as_never_held(store: Store, where: Place, key: str, k: Any) -> None:
    """The read of `key` at `k` is the read of a key that never existed, field for
    field."""
    held = await store.get(where, key, None, k)
    never = await store.get(where, f"never-{key}", None, k)
    assert (held["found"], held["verdict"]) == (False, "no_recorded_assertion"), held
    assert stable(held) == stable(never), (held, never)


async def _exact(store: Store, place: Place, facts: dict[str, Any]) -> World:
    then = await store.exact(place, EXPIRED, None, facts[EXPIRED]["v2"]["recorded_at"])
    # A head past its expiry is read at a record time before it with its text of then.
    assert said(then) == TEXTS[EXPIRED][1], then
    today = await store.post("memory.get", store.key(place, EXPIRED))
    assert today.json()["found"] is False, today.text
    for version, text in zip(("v1", "v2"), TEXTS[DELETED], strict=True):
        k = facts[DELETED][version]["recorded_at"]
        deleted = await store.exact(place, DELETED, None, k, memory_id=facts[DELETED]["id"])
        # A deleted key is found by address with its text of then, marked as deleted since.
        assert said(deleted) == text and deleted["since"] == "deleted", deleted
    marker = await store.get(place, REDACTED, None, facts[REDACTED]["v1"]["recorded_at"])
    assert (marker["verdict"], marker["value"]) == ("redacted", None), marker
    assert marker["redacted_at"] and marker["redaction_reason"].startswith("leak"), marker
    assert all(text not in str(marker) for text in TEXTS[REDACTED]), marker
    user, gone = _erased_user(place), _erased_namespace(place)
    for version in ("v1", "v2"):
        await _same_as_never_held(store, user, ERASED, facts[ERASED][version]["recorded_at"])
    for key in NAMESPACE_KEYS:
        await _same_as_never_held(store, gone, key, facts["k_gone"])
    for where, k in ((user, facts[ERASED]["v2"]["recorded_at"]), (gone, facts["k_gone"])):
        scope = store.scope(where)
        listed = await store.ok("memory.list", **scope, known_as_of=k)
        assert listed["entries"] == [], listed
        changed = await store.ok(
            "memory.changes", namespace=where.namespace, user_id=where.user_id, since=store.t0
        )
        assert changed["changes"] == [], changed
    served = await store.ok(
        "run.reliance", namespace=place.namespace, run_id=facts["run_id"], include_content=True
    )
    assert all(word not in str(served) for word in GONE), served
    # The delete's refusal bars the text from being written again, to any span.
    span = {"valid_from": store.at(-20), "valid_to": store.at(-10)}
    body = {"namespace": place.namespace, "user_id": place.user_id, "memory_key": REDACTED}
    refusal = await store.refused(
        "memory.amend", 422, "VALIDATION_FAILED", **body, value=TEXTS[DELETED][1], **span
    )
    assert refusal["reason"] == "forgotten", refusal
    return {}


def _record_times(facts: dict[str, Any]) -> list[Any]:
    keys = (EXPIRED, DELETED, REDACTED, ERASED)
    return [facts[key][version]["recorded_at"] for key in keys for version in ("v1", "v2")]


async def _search(store: Store, place: Place, facts: dict[str, Any]) -> World:
    wide = Place(place.namespace, "")
    for k in _record_times(facts):
        for key in (DELETED, REDACTED, ERASED):
            for op in ("memory.search", "search.query"):
                out = await store.search(wide, QUERIES[key], None, k, op=op)
                assert all(word not in str(out) for word in GONE), (key, k, out)
                assert DELETED not in [hit["memory_key"] for hit in out["hits"]], out
    await store.found(place, EXPIRED, [facts[EXPIRED]["v2"]["recorded_at"]])
    gone = _erased_namespace(place)
    for text in NAMESPACE_KEYS.values():
        out = await store.search(gone, text[:20], None, facts["k_gone"])
        assert out["hits"] == [] and all(word not in str(out) for word in GONE), out
    k = facts[DELETED]["v2"]["recorded_at"].isoformat()
    printed = await store.cli(
        "search", QUERIES[DELETED], "--known-as-of", k, namespace=place.namespace
    )
    assert all(word not in str(printed) for word in GONE), printed
    return {}


async def _ask(store: Store, place: Place, facts: dict[str, Any]) -> World:
    wide = Place(place.namespace, "")
    for k in _record_times(facts):
        for key in (DELETED, REDACTED, ERASED):
            out = await store.ask(wide, QUERIES[key], None, k)
            assert all(word not in str(out) for word in GONE), (key, k, out)
            assert DELETED not in out["memory_keys"], out
    return {}


SCENARIO = Scenario(
    id="U22",
    write=_write,
    checks={"exact": _exact, "search": _search, "ask": _ask},
    commands=frozenset({"search"}),
    erases_a_user=True,
)
