"""The hidden-text part of the extractor contract: the reference extractor
declares `hidden_text`, the server reads the declaration (true only when it says
`true`), the reasons a block can carry are the ones the contract page lists and the
ones the server detects, and a hidden slide or sheet maps to its labelled reason."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest

from loom_extractor import hidden, service
from server.core.paths import REPO_ROOT
from server.knowledge.app import extractors
from server.knowledge.domain import hidden_text
from server.knowledge.domain.extract.artifact import Locator

TOKEN = "t" * 24


async def test_the_reference_extractor_declares_hidden_text_and_the_server_reads_it() -> None:
    app = service.create_app(service.Config(token=TOKEN))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x") as c:
        r = await c.get("/v1/capabilities", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.json()["hidden_text"] is True and r.json()["contract_version"] == 1
    assert extractors._capabilities(r.content).hidden_text is True


@pytest.mark.parametrize(
    ("declared", "read"), [(True, True), (False, False), ("true", False), (1, False), (None, False)]
)
def test_hidden_text_reads_true_only_when_declared_true(declared: Any, read: bool) -> None:
    body: dict[str, Any] = {
        "contract_version": 1,
        "extractor": {"name": "x"},
        "max_bytes": 1,
        "formats": [],
    }
    assert extractors._capabilities(json.dumps(body).encode()).hidden_text is False
    body["hidden_text"] = declared
    assert extractors._capabilities(json.dumps(body).encode()).hidden_text is read


def test_the_reasons_are_those_the_contract_page_lists() -> None:
    page = (REPO_ROOT / "docs/reference/extractor-contract.md").read_text()
    (row,) = [
        line
        for line in page.splitlines()
        if line.startswith("| `blocks[].attrs.hidden_text.reason`")
    ]
    listed = set(re.findall(r"`([a-z_]+)`", row.split("|")[3]))
    assert listed == hidden.REASONS


def test_the_extractor_detects_the_reasons_the_server_leaves_out_of_agent_reads() -> None:
    """The extractor cannot import the server: the two lists are kept equal here."""
    assert hidden.REASONS == hidden_text.DETECTED
    assert not hidden_text.DETECTED & hidden_text.LABELLED_ONLY


@pytest.mark.parametrize(
    ("fmt", "locator", "mark"),
    [
        ("pptx", Locator(page_start=3, page_end=3), ("hidden_slide", "slide 3")),
        ("xlsx", Locator(sheet="Costs", row_start=1, row_end=9), ("hidden_sheet", "sheet Costs")),
        ("docx", Locator(), None),  # `hidden` means a slide or a sheet only
    ],
)
def test_a_hidden_slide_or_sheet_maps_to_its_labelled_reason(
    fmt: str, locator: Locator, mark: tuple[str, str] | None
) -> None:
    assert hidden_text.block_mark(fmt, {"hidden": True}, locator) == mark
    assert hidden_text.block_mark(fmt, {}, locator) is None


def test_a_detected_mark_reads_as_the_extractor_wrote_it() -> None:
    attrs = {"hidden_text": {"reason": "vanish", "place": "paragraph 4"}}
    assert hidden_text.block_mark("docx", attrs, Locator()) == ("vanish", "paragraph 4")
