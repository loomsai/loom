"""The screen of a bulk write's entries (`screening.screen_texts`, through
`writes._screened_entries`), of a source worker's puts (`source_worker_turns`) and of a
sync turn (`source_sync._screen_policy`).

A defect these fail on: one decisions read per entry, a refused entry not named, an
entry's title kept unmasked, a refused call counted as masking its earlier entries, a
worker put that reads its source's controls and compiles its allow patterns every time,
a worker put refused with a code a deployed worker stops its turn on, and a connected
source's turn screened under the deployment default in place of its own policy.

The credential-shaped values are joined from parts while a test runs.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import SecretRefusedError
from server.knowledge.api.models_knowledge import _KnowledgeBulkEntry
from server.knowledge.app import screening, source_sync, source_worker_turns, writes
from server.knowledge.domain import screen
from server.knowledge.domain.source_controls import Controls
from server.knowledge.store import held_items
from server.settings import settings
from tests.unit import test_source_worker_ops as ops
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

CLOUD = "AKIA" + "Q7" * 8
KEY = b"k" * 32


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The gate open, the hold key stubbed, each decisions read recorded by its URIs."""
    seen: list[list[str]] = []

    async def opened() -> bool:
        return True

    async def key() -> bytes:
        return KEY

    async def decisions(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
        seen.append(list(uris))
        return {"docs/b.md": {screen.span_key(KEY, CLOUD): "released"}}

    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "decisions_for", decisions)
    return seen


def _entry(uri: str, content: str, title: str = "") -> _KnowledgeBulkEntry:
    return _KnowledgeBulkEntry(source_uri=uri, content=content, title=title)


async def test_every_entry_is_screened_with_one_decisions_read_for_those_that_hold_a_value(
    reads: list[list[str]],
) -> None:
    entries = [
        _entry("docs/a.md", f"key {CLOUD}", title=f"about {CLOUD}"),
        _entry("docs/b.md", f"key {CLOUD}"),
        _entry("docs/c.md", "nothing here"),
    ]
    out, screens = await writes._screened_entries("acme", "eng", entries)
    assert reads == [["docs/a.md", "docs/b.md"]]
    assert out[0].content == f"key {screen.mask('cloud_key')}"
    assert out[0].title == f"about {screen.mask('cloud_key')}"
    assert out[1].content == f"key {CLOUD}"  # a person released it in that document
    assert out[2].content == "nothing here" and list(screens) == [e.source_uri for e in entries]
    assert screens["docs/a.md"].masked == 1 and not screens["docs/c.md"].drop_original


async def test_a_refused_entry_refuses_the_call_and_is_named(
    reads: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_secret_policy_default", "refuse")
    entries = [_entry("docs/c.md", "plain"), _entry("docs/a.md", f"key {CLOUD}")]
    with pytest.raises(SecretRefusedError) as e:
        await writes._screened_entries("acme", "eng", entries)
    assert e.value.extra["entry"] == 1 and e.value.extra["kinds"] == ["cloud_key"]


async def test_a_worker_turn_reads_its_sources_controls_once_for_all_its_puts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[str] = []

    async def controls_of(src: Any) -> Controls:
        read.append(src.name)
        return Controls(src.source_id, secret_policy="hold", secret_allow_patterns=("acme-\\d+",))

    monkeypatch.setattr(source_worker_turns.source_controls, "controls_of", controls_of)
    source_worker_turns._turn_policies.clear()
    src = SimpleNamespace(org="acme", namespace="eng", name="decks", source_id="s1")
    turn = SimpleNamespace(src=src, holder="h1")
    first = await source_worker_turns._screen_policy(turn)  # type: ignore[arg-type]
    again = await source_worker_turns._screen_policy(turn)  # type: ignore[arg-type]
    assert first is again and read == ["decks"]
    assert (first.policy, first.source_name) == ("hold", "decks")
    # another turn of the source reads them again
    await source_worker_turns._screen_policy(SimpleNamespace(src=src, holder="h2"))  # type: ignore[arg-type]
    assert read == ["decks", "decks"]
    source_worker_turns._turn_policies.clear()


async def test_a_refused_call_counts_no_value_of_the_entries_before_it(
    reads: list[list[str]],
) -> None:
    entries = [_entry("docs/a.md", f"key {CLOUD}"), _entry("docs/c.md", f"also {CLOUD}")]
    pol = screening.ScreenPolicy("refuse", allow=())
    with screening.sync_turn(pol) as counts, pytest.raises(SecretRefusedError):
        await screening.screen_texts(
            "acme", "eng", [(e.source_uri, e.content, "", "") for e in entries], pol
        )
    assert (counts.masked, counts.held, counts.refused) == (0, 0, 1)


def test_a_worker_put_its_policy_refuses_answers_a_code_every_worker_goes_past(
    world: ops._World,
    library: ops._Library,
    monkeypatch: pytest.MonkeyPatch,
    reads: list[list[str]],
) -> None:
    """Fails when the put answers SECRET_REFUSED, which a worker built before the screen
    does not count against the one document, or stores the document."""
    world.assign()
    claim = ops._claim().claim

    async def refusing(s: Any) -> Controls:
        return Controls(s.source_id, secret_policy="refuse")

    monkeypatch.setattr(source_worker_turns.source_controls, "controls_of", refusing)
    source_worker_turns._turn_policies.clear()
    writes_before = library.writes
    refused = ops._refused(
        lambda: ops._put(claim, ops._upload(text=f"{ops.TEXT} {CLOUD}")), "VALIDATION_FAILED"
    )
    assert refused.status_code == 422
    assert refused.extra["reason"] == "secret_refused" and refused.extra["kinds"] == ["cloud_key"]
    assert CLOUD not in str(refused.to_detail())
    assert library.writes == writes_before and not library.docs
    source_worker_turns._turn_policies.clear()


async def test_a_connected_sources_turn_screens_under_its_own_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source no gate governs (a connected or a worker source) takes the
    deployment default in place of the policy and patterns its controls hold."""
    read: list[str] = []

    async def controls_of(src: Any) -> Controls:
        read.append(src.name)
        return Controls(src.source_id, secret_policy="refuse", secret_allow_patterns=("acme-\\d+",))

    monkeypatch.setattr(source_sync.source_controls, "controls_of", controls_of)
    src = SimpleNamespace(name="mail", source_id="s9", credential_mode="connected")
    pol = await source_sync._screen_policy(src, None)  # type: ignore[arg-type]
    assert (pol.policy, pol.source_name, read) == ("refuse", "mail", ["mail"])
    assert pol.allow[0].fullmatch("acme-7")
