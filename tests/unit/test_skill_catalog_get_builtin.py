"""skill.get reads one built-in skill: `SKILL.md`, its frontmatter and the files beside it.

These tests fail when a file's `bytes` or `sha256` differs from the manifest's size and
digest, when `text` is filled without `include_files`, when `path` answers more than
its file, or when `frontmatter` differs from the mapping the package rules' loader
builds for the same text.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

import pytest

from server.core.paths import AGENT_GUIDE_DIR, REPO_ROOT, SERVED_SKILLS_DIR
from server.identity.api.models_skills import SkillGetInput
from server.identity.app import skills
from server.identity.domain import skill_format as sf
from server.memory.domain.okf_bundle import split_frontmatter
from server.settings import settings

FOLDERS = {
    "loom": AGENT_GUIDE_DIR,
    "loom-code": SERVED_SKILLS_DIR / "loom-code",
    "loom-memory": SERVED_SKILLS_DIR / "loom-memory",
}
TRACKED = {
    "loom": "skills/loom",
    "loom-code": "server/transport/served_skills/loom-code",
    "loom-memory": "server/transport/served_skills/loom-memory",
}
MANIFEST = json.loads((SERVED_SKILLS_DIR / "manifest.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "build_commit", "abc1234")


def _get(name: str, **fields: Any) -> dict[str, Any]:
    asked = SkillGetInput(org="o", namespace="n", name=name, kind="builtin", **fields)
    return asyncio.run(skills.handle_skill_get(asked)).model_dump()


def _on_disk(name: str, path: str) -> bytes:
    return (FOLDERS[name] / path).read_bytes()


def _entry(name: str, path: str, *, text: bool) -> dict[str, Any]:
    raw = _on_disk(name, path)
    return {
        "path": path,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "text": raw.decode("utf-8") if text else "",
    }


@pytest.mark.parametrize("name", sorted(FOLDERS))
def test_a_built_in_answers_skill_md_as_stored_and_where_it_comes_from(name: str) -> None:
    answer = _get(name)
    assert answer["found"] is True
    assert (answer["namespace"], answer["name"], answer["kind"]) == ("", name, "builtin")
    assert answer["content"] == _on_disk(name, "SKILL.md").decode("utf-8")
    # The tracked folder exists, and the commit is the serving build's.
    assert answer["origin"] == {"source": {"repo": "", "path": TRACKED[name], "commit": "abc1234"}}
    assert (REPO_ROOT / TRACKED[name] / "SKILL.md").is_file()
    assert answer["build_commit"] == "abc1234"


@pytest.mark.parametrize("name", sorted(FOLDERS))
def test_the_frontmatter_is_the_mapping_the_package_rules_loader_builds(name: str) -> None:
    answer = _get(name)
    front, _body, found = split_frontmatter(answer["content"])
    loaded = sf._load_frontmatter(front, sf._Notes())
    assert found and loaded is not None
    assert answer["frontmatter"] == loaded[1]
    assert answer["description"] == loaded[1]["description"]
    assert answer["frontmatter"]["name"] == name
    # The check answers the same name and description for the same text.
    report = sf.check_package([("SKILL.md", answer["content"])])
    assert (report.name, report.description) == (name, answer["description"])


def test_the_guides_frontmatter_keeps_its_nested_metadata() -> None:
    metadata = _get("loom")["frontmatter"]["metadata"]
    assert list(metadata) == ["version"]
    assert isinstance(metadata["version"], str) and metadata["version"]


@pytest.mark.parametrize(
    "text",
    ["no frontmatter", "---\nname: [unclosed\n---\n", "---\na: &x 1\nb: *x\n---\n"],
    ids=["none", "unloadable", "alias"],
)
def test_a_built_in_whose_frontmatter_does_not_load_fails_the_read(text: str) -> None:
    with pytest.raises(RuntimeError, match="does not load"):
        skills._frontmatter(text)


def test_a_served_skills_files_carry_the_manifests_size_and_digest() -> None:
    assert [s["frontmatter"]["name"] for s in MANIFEST["skills"]] == ["loom-memory", "loom-code"]
    for skill in MANIFEST["skills"]:
        expected = [
            {
                "path": f["path"],
                "bytes": f["size"],
                "sha256": f["digest"].removeprefix("sha256:"),
                "text": "",
            }
            for f in skill["files"]
            if f["path"] != "SKILL.md"
        ]
        assert expected, skill
        assert _get(skill["frontmatter"]["name"])["files"] == expected


@pytest.mark.parametrize("name", sorted(FOLDERS))
def test_files_list_every_other_file_and_no_text_unless_asked(name: str) -> None:
    others = sorted(p.name for p in FOLDERS[name].iterdir() if p.name != "SKILL.md")
    assert others == ["reference.md"]
    assert _get(name)["files"] == [_entry(name, path, text=False) for path in others]
    assert _get(name, include_files=False)["files"] == _get(name)["files"]


@pytest.mark.parametrize("name", sorted(FOLDERS))
def test_include_files_fills_the_text_the_size_and_digest_describe(name: str) -> None:
    files = _get(name, include_files=True)["files"]
    assert files == [_entry(name, "reference.md", text=True)]
    for file in files:
        raw = file["text"].encode("utf-8")
        assert (len(raw), hashlib.sha256(raw).hexdigest()) == (file["bytes"], file["sha256"])


def test_path_answers_its_file_alone_with_its_text() -> None:
    one = [_entry("loom-memory", "reference.md", text=True)]
    assert _get("loom-memory", path="reference.md")["files"] == one
    assert _get("loom-memory", path="reference.md", include_files=True)["files"] == one
    # `SKILL.md` is `content`, never an entry of `files`; a path is matched whole.
    for path in (
        "missing.md",
        "SKILL.md",
        "Reference.md",
        "./reference.md",
        "../loom/reference.md",
    ):
        answer = _get("loom-memory", path=path, include_files=True)
        assert answer["found"] is True and answer["files"] == [], path
        assert answer["content"] == _on_disk("loom-memory", "SKILL.md").decode("utf-8")


def test_an_answer_shares_no_value_with_the_cached_read() -> None:
    asked = SkillGetInput(org="o", namespace="n", name="loom", kind="builtin", include_files=True)
    first = asyncio.run(skills.handle_skill_get(asked))
    first.frontmatter["metadata"]["version"] = "changed"
    first.files[0].text = "changed"
    again = _get("loom", include_files=True)
    assert again["frontmatter"]["metadata"]["version"] != "changed"
    assert again["files"] == [_entry("loom", "reference.md", text=True)]
    assert _get("loom")["files"][0]["text"] == ""
