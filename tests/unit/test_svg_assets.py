"""Every SVG the repository ships is well-formed XML: a browser draws an SVG icon or image
only then, and shows nothing (a tab keeps its default icon) otherwise."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SVGS = sorted(
    path
    for folder in ("frontend/public", "frontend/src", "docs/public", "integrations")
    for path in (ROOT / folder).rglob("*.svg")
    if "node_modules" not in path.parts
)


def test_the_shipped_svgs_are_found() -> None:
    assert ROOT / "frontend/public/favicon.svg" in SVGS


@pytest.mark.parametrize("svg", SVGS, ids=lambda path: str(path.relative_to(ROOT)))
def test_an_svg_is_well_formed_xml(svg: Path) -> None:
    assert ET.parse(svg).getroot().tag == "{http://www.w3.org/2000/svg}svg"
