"""Each @mastra/memory mention outside an import names the version the TypeScript SDK tests."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGES = (
    "sdk/typescript/README.md",
    "docs/features/integrations/frameworks.md",
    "docs/reference/typescript-sdk.md",
)


def test_every_mastra_memory_mention_names_the_tested_version() -> None:
    package = json.loads((ROOT / "sdk/typescript/package.json").read_text())
    tested = package["devDependencies"]["@mastra/memory"]
    for page in PAGES:
        # Only an import specifier (`from "@mastra/memory"` or a subpath of it) names the
        # package without a version.
        text = re.sub(r"from ([\"'])@mastra/memory(?:/[\w/-]+)?\1", "", (ROOT / page).read_text())
        specs = re.findall(r"@mastra/memory(@[^\s`'\"]*)?", text)
        assert specs, f"{page} does not name @mastra/memory"
        assert set(specs) == {f"@{tested}"}, (
            f"{page} names {sorted({'@mastra/memory' + s for s in specs})};"
            f" CI tests @mastra/memory@{tested}"
        )
