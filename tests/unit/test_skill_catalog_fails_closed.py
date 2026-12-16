"""skill.list and skill.get fail when a built-in skill cannot be read.

The catalog is read from the manifest and the files of the served skills, and from the
two files of the agent guide. These tests fail when a read with the manifest or one of
those files missing answers a catalog, short or empty, instead of failing on that file.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from server.core import served_skills
from server.core.paths import AGENT_GUIDE_DIR, SERVED_SKILLS_DIR
from server.identity.api.models_skills import SkillGetInput, SkillListInput
from server.identity.app import skills


@pytest.fixture(autouse=True)
def _reads_are_not_cached() -> Iterator[None]:
    # Both reads are cached for the process. Cleared before, so the test reads the
    # folder it sets, and after, so the tests beside it read the image's files.
    served_skills.shipped.cache_clear()
    skills._builtins.cache_clear()
    yield
    served_skills.shipped.cache_clear()
    skills._builtins.cache_clear()


def _no_manifest(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(served_skills, "SERVED_SKILLS_DIR", folder)


def _no_served_file(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The image's manifest and files, less one file the manifest lists.
    shutil.copytree(SERVED_SKILLS_DIR, folder, dirs_exist_ok=True)
    (folder / "loom-memory" / "reference.md").unlink()
    monkeypatch.setattr(served_skills, "SERVED_SKILLS_DIR", folder)


def _no_guide_file(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.copy(AGENT_GUIDE_DIR / "SKILL.md", folder)
    monkeypatch.setattr(skills, "AGENT_GUIDE_DIR", folder)


# How the image is broken, the file that is missing, and the skill that file belongs to.
BROKEN: list[tuple[Callable[[Path, pytest.MonkeyPatch], None], str, str]] = [
    (_no_manifest, "manifest.json", "loom-memory"),
    (_no_manifest, "manifest.json", "loom-code"),
    (_no_served_file, "loom-memory/reference.md", "loom-memory"),
    (_no_guide_file, "reference.md", "loom"),
]


def _reads(name: str) -> dict[str, Callable[[], Any]]:
    """Every read that answers from the built-in skills, `name` among them."""
    scope = {"org": "o", "namespace": "n"}
    return {
        "list": lambda: skills.handle_skill_list(SkillListInput(**scope)),
        "list builtin": lambda: skills.handle_skill_list(SkillListInput(**scope, kind="builtin")),
        "count": lambda: skills.handle_skill_list(SkillListInput(**scope, count_only=True)),
        "get": lambda: skills.handle_skill_get(SkillGetInput(**scope, name=name, kind="builtin")),
    }


@pytest.mark.parametrize(
    ("break_image", "missing", "name"),
    BROKEN,
    ids=[f"{b.__name__.removeprefix('_')}-{name}" for b, _missing, name in BROKEN],
)
def test_a_read_fails_on_the_file_that_cannot_be_read(
    break_image: Callable[[Path, pytest.MonkeyPatch], None],
    missing: str,
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    break_image(tmp_path, monkeypatch)
    for read in _reads(name).values():
        with pytest.raises(FileNotFoundError) as failed:
            asyncio.run(read())
        # The read's own failure, on the missing file: no rows and no body are answered.
        assert Path(failed.value.filename) == tmp_path / missing


def test_the_whole_image_answers_the_three_skills() -> None:
    # The control: the same reads answer when every file is in place.
    listed = asyncio.run(_reads("loom")["list"]())
    assert [s.name for s in listed.skills] == ["loom", "loom-code", "loom-memory"]
    assert listed.total == 3
    for name in ("loom", "loom-code", "loom-memory"):
        assert asyncio.run(_reads(name)["get"]()).found is True
