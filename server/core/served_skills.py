"""The skills the image holds for the MCP skills extension, read once per process.

The files and their manifest are generated from the Claude Code plugin's skills
(`scripts/codegen/served_skills.py`): product text, the same for every tenant. The MCP
transport serves them and `skill.list` and `skill.get` catalog them. Both read through
`shipped`, so they answer the same entries, and a manifest that cannot be read fails
both.
"""

from __future__ import annotations

import functools
import json
from typing import Any

from server.core.paths import SERVED_SKILLS_DIR


@functools.cache
def shipped() -> tuple[tuple[dict[str, Any], ...], dict[str, str]]:
    """Every shipped skill as its `skills/list` entry, and each file's text by URI. The
    text is the file's bytes decoded, so its UTF-8 length and digest are the manifest's."""
    manifest = json.loads((SERVED_SKILLS_DIR / "manifest.json").read_bytes())
    entries: list[dict[str, Any]] = []
    texts: dict[str, str] = {}
    for skill in manifest["skills"]:
        name = skill["frontmatter"]["name"]
        resources = []
        for file in skill["files"]:
            uri = f"skill://{name}/{file['path']}"
            texts[uri] = (SERVED_SKILLS_DIR / name / file["path"]).read_bytes().decode("utf-8")
            resources.append({"uri": uri, "digest": file["digest"], "size": file["size"]})
        entries.append(
            {
                "uri": f"skill://{name}/SKILL.md",
                "frontmatter": skill["frontmatter"],
                "resources": resources,
            }
        )
    return tuple(entries), texts
