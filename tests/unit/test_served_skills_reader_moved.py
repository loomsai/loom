"""The MCP transport and the skill catalog read the served skills through one reader.

`server.core.served_skills.shipped` reads the manifest and the files once per process.
The transport serves its entries and `skill.get` catalogs them. These tests fail when
the two read different entries, or when `server/transport/mcp_skills.py` holds a reader
of its own.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
from pathlib import Path
from typing import Any

import pytest

from server.core import served_skills
from server.identity.api.models_skills import SkillGetInput
from server.identity.app import skills
from server.settings import settings
from server.transport import mcp_skills


def _get(name: str) -> dict[str, Any]:
    asked = SkillGetInput(org="o", namespace="n", name=name, kind="builtin", include_files=True)
    return asyncio.run(skills.handle_skill_get(asked)).model_dump()


def test_the_transport_and_the_catalog_call_the_same_reader() -> None:
    assert mcp_skills.shipped is served_skills.shipped
    assert skills.shipped is served_skills.shipped
    # Read once per process: both get the same objects.
    assert served_skills.shipped() is served_skills.shipped()


def test_the_catalog_answers_the_entries_the_transport_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "mcp_skills_enabled", True)
    entries = mcp_skills.served("coding", None)
    assert {e["frontmatter"]["name"] for e in entries} == {"loom-memory", "loom-code"}
    for entry in entries:
        name = entry["frontmatter"]["name"]
        answer = _get(name)
        assert answer["description"] == entry["frontmatter"]["description"]
        content = answer["content"].encode("utf-8")
        catalog = {"SKILL.md": (len(content), hashlib.sha256(content).hexdigest())}
        catalog |= {f["path"]: (f["bytes"], f["sha256"]) for f in answer["files"]}
        transport = {
            r["uri"].removeprefix(f"skill://{name}/"): (
                r["size"],
                r["digest"].removeprefix("sha256:"),
            )
            for r in entry["resources"]
        }
        assert catalog == transport
        # The text a client reads over MCP is the text the catalog answers.
        texts = {"SKILL.md": answer["content"]} | {f["path"]: f["text"] for f in answer["files"]}
        for resource in entry["resources"]:
            read = mcp_skills.answer("resources/read", 1, {"uri": resource["uri"]}, "coding", None)
            assert read is not None
            (served,) = read["result"]["contents"]
            assert served["text"] == texts[resource["uri"].removeprefix(f"skill://{name}/")]


def test_mcp_skills_holds_no_reader_of_its_own() -> None:
    assert not hasattr(mcp_skills, "_shipped")
    tree = ast.parse(Path(mcp_skills.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    } | {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    # It reads no file: no path of the image, no JSON parser, no cache of its own.
    assert not imported & {"json", "functools", "SERVED_SKILLS_DIR", "server.core.paths"}
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attributes = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not (names | attributes) & {"open", "read_bytes", "read_text", "SERVED_SKILLS_DIR"}
    assert "shipped" in imported and "server.core.served_skills" in imported
