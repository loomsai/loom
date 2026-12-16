"""Generate sdk/python/loom/_section_split.py, the SDK's copy of the section split.

`loom docs stale` compares a marked section of a repository document with the
checkout's copy by the hashes the server gives it (`section_sha256`). The server's
module (`server/knowledge/domain/section_split.py`) is standard library only and valid
Python 3.11, so the SDK carries it byte for byte under a header naming its source;
`tests/fixtures/doc_sections/` pins the answers of both.

    python scripts/codegen/sdk_section_split.py          # rewrite the copy
    python scripts/codegen/sdk_section_split.py --check  # exit 1 when it is stale
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.codegen.common import GeneratedFile, generator_main  # noqa: E402

COMMAND = "python scripts/codegen/sdk_section_split.py"
SOURCE = ROOT / "server" / "knowledge" / "domain" / "section_split.py"
TARGET = GeneratedFile(ROOT / "sdk" / "python" / "loom" / "_section_split.py", COMMAND)

HEADER = f"""\
# Generated from server/knowledge/domain/section_split.py by
# `{COMMAND}`; do not edit this copy.
"""


def build() -> str:
    return HEADER + SOURCE.read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    return generator_main(__doc__, TARGET, build, argv)


if __name__ == "__main__":
    sys.exit(main())
