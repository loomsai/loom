"""The served skills are generated from the Claude Code plugin's skill files.

The committed files are current; a plugin edit that touches a passage the
generator replaces, or adds text only the plugin can honour, fails the
generator instead of reaching a served skill; a file, a skill or a listing
larger than a client accepts fails it too.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.codegen import served_skills as gen
from scripts.codegen.served_skills import Served, ServedSkillError

ROOT = Path(__file__).resolve().parents[2]


def test_the_committed_served_skills_are_current() -> None:
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "codegen" / "served_skills.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr


def test_a_stale_or_orphan_file_fails_the_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for path, data in gen.build().items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(data)
    assert gen.sync(check=True, target=tmp_path) == 0
    (tmp_path / "loom-code" / "SKILL.md").write_text("edited by hand\n")
    assert gen.sync(check=True, target=tmp_path) == 1
    assert "loom-code/SKILL.md is stale" in capsys.readouterr().err
    (tmp_path / "loom-code" / "SKILL.md").write_bytes(gen.build()["loom-code/SKILL.md"])
    (tmp_path / "loom-code" / "scripts").mkdir()
    (tmp_path / "loom-code" / "scripts" / "run.sh").write_text("echo\n")
    assert gen.sync(check=True, target=tmp_path) == 1
    assert "orphan (no source)" in capsys.readouterr().err


# ---- the transform ----


def test_a_passage_the_plugin_reworded_fails_until_the_table_follows() -> None:
    spec = Served(replace=(("The plugin's hooks capture it. ", ""),))
    assert gen.transform("The plugin's hooks capture it. Write facts.", spec) == "Write facts."
    with pytest.raises(ServedSkillError, match="occurs 0 times"):
        gen.transform("Hooks of the plugin capture it. Write facts.", spec)
    with pytest.raises(ServedSkillError, match="occurs 2 times"):
        gen.transform("The plugin's hooks capture it. " * 2, spec)


def test_a_dropped_section_ends_at_the_next_heading_of_its_level() -> None:
    text = "# T\n\n## Keep\n\na\n\n## Drop\n\nb\n\n### Inside\n\nc\n\n## After\n\nd\n"
    assert gen.transform(text, Served(drop_sections=("## Drop",))) == (
        "# T\n\n## Keep\n\na\n\n## After\n\nd\n"
    )
    with pytest.raises(ServedSkillError, match="occurs 0 times"):
        gen.transform(text, Served(drop_sections=("## Gone",)))


@pytest.mark.parametrize(
    ("sentence", "names"),
    [
        ("The Stop hook saves the turn.", "a hook"),
        ("When this Plugin is installed, reads are refused.", "the plugin"),
        ("Run /loom-optimize afterwards.", "a slash command"),
        ("Run /loom:loom-setup first.", "a slash command"),
        ("Run /clickhouse-loom:loom-setup first.", "a slash command"),
        ("Set LOOM_CODE_SHUNT=off to disable it.", "a client environment variable"),
        ("Scripts live under $CLAUDE_PROJECT_DIR.", "a client environment variable"),
        ("Not in LOCAL-FIRST sessions.", "local-first mode"),
        ("Current branch: !`git branch --show-current`", "a `!` command"),
        ("Follow @docs/guide.md first.", "an `@` file reference"),
        ("Then use the loom-status skill.", "`loom-status`, which is not served"),
    ],
)
def test_text_only_the_plugin_can_honour_never_reaches_a_served_skill(
    sentence: str, names: str
) -> None:
    with pytest.raises(ServedSkillError, match=names):
        gen.transform(
            f"# T\n\n{sentence}\n", Served(), unserved=("loom-status",), where="x/SKILL.md"
        )


def test_tool_names_and_section_tags_are_not_mistaken_for_plugin_text() -> None:
    text = "Call `loom_memory_set`; read `<namespace_guide>`; `name@1.2` is a version.\n"
    assert gen.transform(text, Served(), unserved=("loom-status",)) == text


# ---- the frontmatter ----


def test_the_frontmatter_is_written_as_a_name_and_a_one_line_description() -> None:
    source = (
        '---\nname: loom-x\ndescription: >\n  Use it: "always".\n  NOT otherwise.\n---\n\n# X\n'
    )
    text, frontmatter = gen.skill_md(source, "loom-x")
    assert frontmatter == {"name": "loom-x", "description": 'Use it: "always". NOT otherwise.'}
    assert text == (
        '---\nname: loom-x\ndescription: "Use it: \\"always\\". NOT otherwise."\n---\n\n# X\n'
    )
    assert yaml.safe_load(text.split("\n---\n", 1)[0][4:]) == frontmatter


@pytest.mark.parametrize(
    "front",
    [
        "name: loom-x\ndescription: d\ndisable-model-invocation: true",
        "name: loom-x\ndescription: d\nallowed-tools: Bash",
        "name: loom-y\ndescription: d",
        "name: loom-x",
    ],
)
def test_a_frontmatter_field_a_served_skill_does_not_carry_fails(front: str) -> None:
    with pytest.raises(ServedSkillError, match="frontmatter"):
        gen.skill_md(f"---\n{front}\n---\n\n# X\n", "loom-x")


# ---- the limits ----


def _skill(description: str = "d") -> list[dict[str, Any]]:
    return [{"frontmatter": {"name": "loom-x", "description": description}}]


def test_a_file_over_the_per_file_limit_fails() -> None:
    gen.check_sizes(_skill(), {"loom-x/SKILL.md": b"x" * gen.FILE_BYTES_MAX})
    with pytest.raises(ServedSkillError, match=r"loom-x/SKILL\.md is 100001 bytes"):
        gen.check_sizes(_skill(), {"loom-x/SKILL.md": b"x" * (gen.FILE_BYTES_MAX + 1)})


def test_a_skill_over_the_per_skill_limit_fails() -> None:
    files = {f"loom-x/{i}.md": b"x" * gen.FILE_BYTES_MAX for i in range(4)}
    gen.check_sizes(_skill(), files)
    with pytest.raises(ServedSkillError, match="loom-x is 400001 bytes"):
        gen.check_sizes(_skill(), {**files, "loom-x/SKILL.md": b"x"})


def test_a_listing_longer_than_every_request_should_carry_fails() -> None:
    fits = gen.LISTING_CHARS_MAX - len("loom-x")
    gen.check_sizes(_skill("d" * fits), {})
    with pytest.raises(ServedSkillError, match="701 characters"):
        gen.check_sizes(_skill("d" * (fits + 1)), {})


def test_the_served_skills_are_within_every_limit() -> None:
    files = gen.build()
    manifest = json.loads(files.pop(gen.MANIFEST))
    assert [s["frontmatter"]["name"] for s in manifest["skills"]] == list(gen.SERVED)
    assert len(manifest["skills"]) <= 100
    gen.check_sizes(manifest["skills"], files)
