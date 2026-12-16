"""`memory.history` says why a version was rejected: over HTTP, through the Python
client and on `loom history versions`, and not for a version whose text is redacted."""

from __future__ import annotations

from typing import Any

from tests.integration._resources import unique_org
from tests.integration.past_time_scenarios._harness import AGENT, Place, Store

TEXT = "the travel budget is fifty thousand euros"
# Two lines: a reviewer's reason is free text.
REASON = "the board withdrew the budget\nsee the minutes of the spring meeting"
PLACE = Place("history-reason", "reviewer")


async def _history(store: Store, key: str) -> list[dict[str, Any]]:
    answer = await store.ok("memory.history", **store.key(PLACE, key))
    return list(answer["rows"])


async def test_a_rejection_reason_is_read_on_every_surface(control_plane_url: str) -> None:
    """A key rejected with a reason lists it on the rejected version and on no other,
    the same over HTTP, through the Python client and on `loom history versions` and its
    `--json`. Fails when a surface drops the reason, when the version before the
    rejection carries one, or when the printed line breaks at the reason's line feed."""
    from loom import Agent

    store = Store(control_plane_url, unique_org("history-reason"))
    key = "travel-budget"
    wrote = await store.set(PLACE, key, TEXT)
    await store.ok("memory.reject", **store.key(PLACE, key), rejection_reason=REASON)

    rejected, written = await _history(store, key)
    assert (rejected["status"], rejected["rejection_reason"]) == ("rejected", REASON), rejected
    assert (written["version"], written["status"]) == (wrote["version"], "active"), written
    assert written["rejection_reason"] is None, written

    async with Agent(
        org=store.org,
        namespace=PLACE.namespace,
        agent=AGENT,
        base_url=store.base_url,
        api_key=store.token,
    ) as agent:
        through_client = await agent.memory.history(key, user_id=PLACE.user_id)
    assert [row["rejection_reason"] for row in through_client] == [REASON, None]

    at = (key, "--agent", AGENT, "--user-id", PLACE.user_id)
    printed = await store.cli("versions", *at, namespace=PLACE.namespace)
    assert [row["rejection_reason"] for row in printed["rows"]] == [REASON, None]
    table = await store.cli("versions", *at, namespace=PLACE.namespace, as_json=False)
    first, second = table.splitlines()
    said = "the board withdrew the budget\\nsee the minutes of the spring meeting"
    shown = f"to now  rejection reason: {said}"
    assert first.startswith(rejected["version_text"]) and first.endswith(shown), table
    assert "reason:" not in second, table


async def test_a_rejection_with_no_reason_lists_none(control_plane_url: str) -> None:
    """`memory.reject` with no reason stores none, and the history answers null for it.
    Fails when the rejected version carries an empty string or any text as its reason."""
    store = Store(control_plane_url, unique_org("history-reason"))
    key = "travel-budget"
    await store.set(PLACE, key, TEXT)
    await store.ok("memory.reject", **store.key(PLACE, key))
    rejected, written = await _history(store, key)
    assert rejected["status"] == "rejected", rejected
    assert (rejected["rejection_reason"], written["rejection_reason"]) == (None, None)


async def test_a_redacted_rejection_lists_no_reason(control_plane_url: str) -> None:
    """A reason can quote the value it rejects, and a redaction rewrites the value and
    leaves the stored reason. Once the rejected version is redacted the history lists it
    as redacted with no reason, and the reason is nowhere in the answer. Fails when the
    answer after the redaction holds the reason, or when the answer before it does not."""
    store = Store(control_plane_url, unique_org("history-reason"))
    key = "travel-budget"
    wrote = await store.set(PLACE, key, TEXT)
    reason = f"wrong: {TEXT}"
    await store.ok("memory.reject", **store.key(PLACE, key), rejection_reason=reason)
    # The live head is not redacted: the key is deleted first.
    await store.ok("memory.delete", **store.key(PLACE, key))
    before = await _history(store, key)
    rejected = next(
        row for row in before if row["status"] == "rejected" and not row["tombstoned_at"]
    )
    assert (rejected["value"], rejected["rejection_reason"]) == (TEXT, reason), before

    named = {"memory_id": wrote["memory_id"], "version": rejected["version_text"]}
    redacted = await store.ok("memory.redact", **named, reason="quoted a figure")
    assert redacted["redacted"], redacted
    answer = await store.ok("memory.history", **store.key(PLACE, key))
    after = {row["version_text"]: row for row in answer["rows"]}
    scrubbed = after[rejected["version_text"]]
    assert scrubbed["redacted_at"] and scrubbed["status"] == "rejected", scrubbed
    assert scrubbed["rejection_reason"] is None, scrubbed
    assert reason not in str(answer), answer


async def test_a_revision_of_a_rejected_row_lists_no_reason(control_plane_url: str) -> None:
    """A reason is about the text it rejected. `memory.update_by_id` of a rejected row
    that runs no conflict check (a `high` row is not embedded) keeps the row rejected
    under its new text, and that version lists no reason: a redaction of the rejected
    version does not reach a version with other text. Fails when the revision carries
    the stored reason, or when the answer after the redaction holds it."""
    store = Store(control_plane_url, unique_org("history-reason"))
    key = "travel-budget"
    wrote = await store.set(PLACE, key, TEXT, sensitivity="high")
    reason = f"wrong: {TEXT}"
    await store.ok("memory.reject", **store.key(PLACE, key), rejection_reason=reason)
    other = "the travel budget is under review"
    revised = await store.ok("memory.update_by_id", memory_id=wrote["memory_id"], value=other)
    assert revised["updated"], revised

    head, rejected, _ = await _history(store, key)
    assert (rejected["value"], rejected["rejection_reason"]) == (TEXT, reason), rejected
    assert (head["value"], head["status"]) == (other, "rejected"), head
    assert head["rejection_reason"] is None, head

    named = {"memory_id": wrote["memory_id"], "version": rejected["version_text"]}
    redacted = await store.ok("memory.redact", **named, reason="quoted a figure")
    assert redacted["redacted"], redacted
    answer = await store.ok("memory.history", **store.key(PLACE, key))
    assert reason not in str(answer), answer
