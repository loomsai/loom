"""The root Agent Skills: `loom`, the guide `mentor.guide` serves, and the memory,
code and status skills generated from the plugin's (test_standalone_skills.py).
They are read by agents on other tools, with no hook to correct a stale name; the
ops they name are checked in test_mentor_guide.py and test_agent_instructions.py."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scripts.codegen import portable_skills

ROOT = Path(__file__).resolve().parents[2]
ROOT_SKILLS = ("loom", *portable_skills.SKILLS)


def _frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    assert m, "SKILL.md needs YAML frontmatter"
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.startswith(" "):
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def test_the_root_skills_are_the_guide_and_the_generated_bundles() -> None:
    names = {p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md")}
    assert names == {"loom", "loom-memory", "loom-code", "loom-status"} == set(ROOT_SKILLS)


@pytest.mark.parametrize("name", ROOT_SKILLS)
def test_skill_frontmatter_follows_agent_skills_shape(name: str) -> None:
    text = (ROOT / "skills" / name / "SKILL.md").read_text()
    fm = _frontmatter(text)
    assert fm["name"] == name
    assert re.search(r"WHEN:|\bUse (when|before)\b", fm["description"]), (
        "description carries the trigger like the MCP tool prose"
    )
    assert len(fm["description"]) <= 1024


def test_marketplace_lists_the_skill_plugin_with_repo_root_source() -> None:
    mp = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    entry = next(p for p in mp["plugins"] if p["name"] == "loom-code-skill")
    assert entry["source"] == "./"
    manifest = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == "loom-code-skill"
