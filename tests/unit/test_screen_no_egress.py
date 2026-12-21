"""Screening a document's text makes no outbound call: the pure screen and the write
path's screen of a token beside a credentialed link, with every socket connect and name
lookup failing the test, mask both.

The credential-shaped values are joined from parts while a test runs.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import screening
from server.knowledge.domain import screen
from server.knowledge.store import held_items
from server.settings import settings
from tests.unit.no_egress import no_sockets

CLOUD = "AKIA" + "Q7" * 8
LINK = "https://" + "deploy:" + "hunter2hunter2" + "@files.example.com/a?sig="
LINK += "Qm9Lp2Xr8Tz4Vw6Yb3Nc5Df7" + "&page=2"
TEXT = f"key {CLOUD} and {LINK} end <!-- a note -->"


def test_the_pure_screen_masks_a_token_and_a_credentialed_link_with_no_connection() -> None:
    with no_sockets():
        r = screen.scan(TEXT, policy="redact", hold_key=b"k" * 32, document="acme\0eng\0a.md")
    assert CLOUD not in r.text and "hunter2" not in r.text and "sig=" not in r.text
    assert len(r.masked) == 2 and r.links_unsigned == 1


async def test_the_write_paths_screen_masks_both_with_no_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def opened() -> bool:
        return True

    async def key() -> bytes:
        return b"k" * 32

    async def none(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "decisions_for", none)
    with no_sockets():
        s = await screening.screen_text(
            org="acme",
            namespace="docs",
            source_uri="kb://acme/a.md",
            content=TEXT,
            title=f"about {CLOUD}",
            description="",
        )
    assert CLOUD not in s.content + s.title and "hunter2" not in s.content
    assert s.masked == 3 and s.drop_original  # the token, the link's user and its signature
