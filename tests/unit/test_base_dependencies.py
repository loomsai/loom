"""What the memory plane and the server core import is a base dependency.

Every install loads `server/memory/` and `server/core/`. A distribution one of them
imports and pyproject.toml declares only in an extra is absent from an install made
without that extra, and the request that reaches the import fails there.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("server/memory", "server/core")

# Import name to distribution name, where the two differ.
DISTRIBUTIONS = {
    "dns": "dnspython",
    "opentelemetry": "opentelemetry-api",
    "re2": "google-re2",
    "yaml": "pyyaml",
}

# Declared only in an extra, with what makes an install without it safe.
COVERED = {
    # The `aws` extra. `object_store.require_client` refuses to start with a document
    # bucket configured and no boto3.
    "boto3",
    # Named only in the `extractor` extra, which pins it for the PDF parser. The base
    # `pyjwt[crypto]` installs it.
    "cryptography",
    # The `lemma` extra. `server/memory/domain/lemmatize.py` catches the failed import
    # and every caller falls open to the plain tokens.
    "lemmagen3",
}


def _name(requirement: str) -> str:
    """The normalised distribution name of a requirement such as `uvicorn[standard]>=0.50`."""
    match = re.match(r"[A-Za-z0-9._-]+", requirement)
    assert match, requirement
    return re.sub(r"[-_.]+", "-", match.group()).lower()


def _imported() -> set[str]:
    """The distribution of every third-party module the packages import, at module
    level or inside a function."""
    modules: set[str] = set()
    for package in PACKAGES:
        for path in (ROOT / package).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    modules.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    modules.add(node.module.split(".")[0])
    third_party = modules - sys.stdlib_module_names - {"server"}
    return {_name(DISTRIBUTIONS.get(module, module)) for module in third_party}


def test_what_the_memory_plane_and_the_core_import_is_a_base_dependency() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    base = {_name(r) for r in project["dependencies"]}
    extras = {_name(r) for group in project["optional-dependencies"].values() for r in group}
    imported = _imported()
    assert {"numpy", "clickhouse-connect", "pyyaml", "boto3"} <= imported, imported

    only_in_an_extra = (imported & extras) - base
    assert only_in_an_extra == COVERED, (
        "imported by server/memory or server/core and declared only in an extra: "
        f"{sorted(only_in_an_extra - COVERED)}; no longer so: {sorted(COVERED - only_in_an_extra)}"
    )
