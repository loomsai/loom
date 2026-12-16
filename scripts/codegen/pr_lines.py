"""Write the coding plugins' copy of the `loom pr decisions` lines,
integrations/claude-code-plugin/lib/pr-lines.json, from sdk/python/loom/pr_lines.py, so
the CLI and the plugin helper print the same words.

    python -m scripts.codegen.pr_lines          # rewrite the file
    python -m scripts.codegen.pr_lines --check  # exit 1 when it is stale

`python -m scripts.codegen.agent_plugin_sync` then copies it to the Codex plugin.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "sdk" / "python"):  # run as a file; the SDK from this checkout
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from loom import pr_lines  # noqa: E402

from scripts.codegen.common import GeneratedFile, generator_main  # noqa: E402

COMMAND = "python -m scripts.codegen.pr_lines"
TARGET = GeneratedFile(ROOT / "integrations/claude-code-plugin/lib/pr-lines.json", COMMAND)


def render() -> str:
    spec = {
        "lines": pr_lines.PR_LINES,
        "found_by": pr_lines.FOUND_BY,
        "reason_words": pr_lines.REASON_WORDS,
        "degraded_words": pr_lines.DEGRADED_WORDS,
        "forge_words": pr_lines.FORGE_WORDS,
    }
    return json.dumps(spec, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    return generator_main(__doc__, TARGET, render, argv)


if __name__ == "__main__":
    raise SystemExit(main())
