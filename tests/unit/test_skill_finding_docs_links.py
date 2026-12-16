"""The dashboard's link from a finding leads to a heading of the skills feature page.

`FINDING_DOCS` in `frontend/src/views/skills/CheckFolder.tsx` maps a finding's code to
an anchor of `docs/features/skills.md`. No link checker reads an anchor the dashboard
builds, so a renamed heading would leave a link that opens the page at its top.
"""

from __future__ import annotations

import re

from tests.unit.markdown_links import anchors
from tests.unit.tracked_files import ROOT

VIEW = ROOT / "frontend" / "src" / "views" / "skills" / "CheckFolder.tsx"
PAGE = ROOT / "docs" / "features" / "skills.md"
_MAP = re.compile(r"export const FINDING_DOCS: Record<string, string> = \{(.*?)\n\};", re.DOTALL)
_ENTRY = re.compile(r'^\s*([a-z_]+): "([^"]+)",$', re.MULTILINE)


def _entries() -> dict[str, str]:
    found = _MAP.search(VIEW.read_text(encoding="utf-8"))
    assert found, f"{VIEW.name} no longer holds FINDING_DOCS as a literal map"
    body = found.group(1)
    entries = dict(_ENTRY.findall(body))
    # Every line of the map is an entry this test read.
    assert len(entries) == len([line for line in body.splitlines() if line.strip()])
    return entries


def test_each_linked_finding_code_names_a_heading_of_the_feature_page() -> None:
    entries = _entries()
    assert {"literal_namespace", "unknown_argument"} <= entries.keys()
    headings = anchors(PAGE)
    missing = {code: anchor for code, anchor in entries.items() if anchor not in headings}
    assert not missing, f"{PAGE.name} has no heading for {missing}"
    # The view builds the address of this page.
    assert 'docsUrl("features/skills.md", FINDING_DOCS[n.code])' in VIEW.read_text(encoding="utf-8")
