"""The standalone skill bundles (`skills/loom-memory/`, `skills/loom-code/`,
`skills/loom-status/`): generated from the plugin's skills, portable, versioned and
attached to a release.

A person installs a bundle by hand where no Loom plugin runs, so nothing corrects it
there: it may name no hook, slash command or script, its frontmatter must pass a chat
client's upload, and its version must be the server's so an older copy can be told
apart. The ops and tools the bundles name are checked in test_agent_instructions.py.
"""

from __future__ import annotations

import io
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

import server
from scripts.codegen import portable_skills
from scripts.codegen import standalone_skills as mod
from scripts.release import prepare

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = "scripts/codegen/standalone_skills.py"
ZIPS = {"loom-memory.zip", "loom-code.zip", "loom-status.zip", "loom-skills.zip"}
# The keys a chat client's upload accepts; any other refuses the skill.
UPLOAD_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def _frontmatter(text: str) -> dict:
    m = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    assert m, "no frontmatter"
    return yaml.safe_load(m.group(1))


def test_the_committed_bundles_are_current() -> None:
    r = subprocess.run(
        [sys.executable, str(ROOT / SCRIPT), "--check"], capture_output=True, text=True, check=False
    )
    assert r.returncode == 0, r.stderr


def test_check_names_a_missing_a_changed_and_an_orphan_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mod, "TARGET", tmp_path)
    assert len(mod.check()) == len(mod.bundles())
    assert all(p.startswith("missing: ") for p in mod.check())
    assert not any(tmp_path.iterdir())  # check wrote nothing
    assert mod.sync() == len(mod.bundles())
    assert mod.check() == []
    # A directory beside the bundles (the guide, `skills/loom/`) is not the generator's.
    (tmp_path / "loom").mkdir()
    (tmp_path / "loom" / "SKILL.md").write_text("kept by hand\n")
    assert mod.check() == [] and mod.sync() == 0
    (tmp_path / "loom-code" / "SKILL.md").write_text("edited by hand\n")
    (tmp_path / "loom-code" / "extra.md").write_text("x\n")
    assert mod.check() == [
        f"differs: {tmp_path / 'loom-code' / 'SKILL.md'}",
        f"orphan (no source): {tmp_path / 'loom-code' / 'extra.md'}",
    ]
    assert mod.main(["--check"]) == 1
    assert mod.sync() == 2
    assert mod.check() == [] and mod.sync() == 0
    assert (tmp_path / "loom" / "SKILL.md").read_text() == "kept by hand\n"


def test_an_anchor_the_source_no_longer_holds_stops_the_generator() -> None:
    edit = portable_skills.Edit("the old sentence", "the new one")
    assert portable_skills.apply("keep the old sentence here", (edit,), "f") == (
        "keep the new one here"
    )
    with pytest.raises(ValueError, match="f: 'the old sentence' is found 0 times"):
        portable_skills.apply("a reworded sentence", (edit,), "f")
    with pytest.raises(ValueError, match="is found 2 times"):
        portable_skills.apply("the old sentence, the old sentence", (edit,), "f")
    span = portable_skills.Edit("from", "X", until="to")
    assert portable_skills.apply("a from b to c to d", (span,), "f") == "a X c to d"
    with pytest.raises(ValueError, match="'to' does not follow 'from'"):
        portable_skills.apply("to a from b", (span,), "f")


@pytest.mark.parametrize(
    "line",
    [
        "The Stop hook saves the turn for you.",
        "The session primer names the namespace.",
        "The plugin's config holds the token.",
        "Run `/loom-optimize` on the namespace.",
        "Run `/loom:loom-setup` (Codex: `$loom-setup`).",
        "Run `/clickhouse-loom:loom-setup` (Codex: `$loom-setup`).",
        "Run `bin/loom-client-status.mjs`.",
        "Run `scripts/ensure-node.sh --check`.",
        "A Loom defect is `improve-loom-for-my-repo`.",
    ],
)
def test_a_plugin_only_sentence_added_to_a_source_skill_fails(tmp_path: Path, line: str) -> None:
    source = tmp_path / "skills"
    shutil.copytree(portable_skills.SOURCE, source)
    assert portable_skills.portable("loom-memory", source)  # the copy is portable as it is
    with (source / "loom-memory" / "reference.md").open("a") as f:
        f.write(f"\n{line}\n")
    with pytest.raises(ValueError, match="still plugin-only after its edits") as e:
        portable_skills.portable("loom-memory", source)
    assert line in str(e.value)


def test_plugin_text_no_edit_covers_fails_the_command_in_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(skill: str) -> dict[str, str]:
        raise ValueError(f"{skill}/SKILL.md: still plugin-only after its edits: ['a hook']")

    monkeypatch.setattr(mod, "portable", refuse)
    assert mod.main(["--check"]) == 1  # no traceback
    assert mod.main([]) == 1


def test_no_bundle_names_a_hook_a_slash_command_a_script_or_an_absent_skill() -> None:
    for path, text in mod.bundles().items():
        assert portable_skills.plugin_only(text) == [], path
    # No script is carried: a client without the plugin has no runtime for it.
    assert {Path(p).name for p in mod.bundles()} <= {"SKILL.md", "reference.md"}


@pytest.mark.parametrize("skill", portable_skills.SKILLS)
def test_a_bundle_is_an_agent_skill_a_chat_upload_accepts(skill: str) -> None:
    text = (mod.TARGET / skill / "SKILL.md").read_text()
    meta = _frontmatter(text)
    assert set(meta) <= UPLOAD_KEYS, set(meta) - UPLOAD_KEYS
    # The skill's name is its directory's.
    assert meta["name"] == skill and NAME.match(skill) and len(skill) <= 64
    assert 0 < len(meta["description"]) <= mod.MAX_DESCRIPTION
    assert "<" not in meta["description"] and ">" not in meta["description"]
    assert meta["license"] == "Apache-2.0"
    assert meta["metadata"] == {"version": server.__version__}
    assert len(text.splitlines()) <= 500
    for file in (mod.TARGET / skill).iterdir():
        assert file.name == "SKILL.md" or f"`{file.name}`" in text, file  # each file is reachable


@pytest.mark.parametrize("skill", portable_skills.SKILLS)
def test_a_bundle_states_its_version_and_what_an_older_copy_does(skill: str) -> None:
    text = (mod.TARGET / skill / "SKILL.md").read_text()
    stated = f"\nLoom version of this copy: {server.__version__}\n\n{mod.STALE_NOTE}"
    # Before the guidance, so a client that keeps only a skill's start keeps it.
    assert text.index(stated) < text.index("\n## ")
    # One sentence: what to read, and to prefer the server's guide when it is newer.
    assert mod.STALE_NOTE.count(". ") == 0 and mod.STALE_NOTE.endswith("this file.\n")


def test_the_reply_a_bundle_reads_the_servers_version_from_carries_it() -> None:
    from server.health import health_router
    from server.insights.app.mentor_guide import _guide
    from server.operations.registry import OPERATIONS_BY_NAME

    fields = OPERATIONS_BY_NAME["mentor.guide"].output_model.model_fields
    assert {"version", "text"} <= fields.keys()
    assert _guide()[0] == server.__version__  # the guide's version is the server's
    assert "/v1/health" in {route.path for route in health_router.routes}
    for carrier in ('`loom_op {op: "mentor.guide"}`', "`GET /v1/health`", "`version`", "`text`"):
        assert carrier in mod.STALE_NOTE, carrier


def test_the_release_bump_moves_a_bundles_version_as_the_generator_writes_it() -> None:
    target = "9.9.9"
    assert target != server.__version__
    want = mod.bundles(target)
    paths = {f"skills/{s}/SKILL.md" for s in portable_skills.SKILLS}
    pins = [p for p in prepare.PINS if p.path in paths]
    assert {p.path for p in pins} == paths
    for path in sorted({p.path for p in pins}):
        text = (ROOT / path).read_text()
        for pin in [p for p in pins if p.path == path]:
            start, end = prepare._matches(pin, text)[0].span("v")
            text = text[:start] + target + text[end:]
        assert text == want[str(Path(path).relative_to(mod.TARGET.relative_to(ROOT)))], path


def _members(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {name: z.read(name) for name in z.namelist()}


def test_each_zip_holds_its_skill_directory_at_the_root() -> None:
    zips = mod.zips()
    assert set(zips) == ZIPS
    assert zips == mod.zips()  # the same bytes on every build
    everything: dict[str, bytes] = {}
    for skill in portable_skills.SKILLS:
        members = _members(zips[f"{skill}.zip"])
        assert all(name.startswith(f"{skill}/") for name in members), sorted(members)
        committed = {f"{skill}/{p.name}": p.read_bytes() for p in (mod.TARGET / skill).iterdir()}
        terms = {f"{skill}/{n}": (ROOT / n).read_bytes() for n in ("LICENSE", "NOTICE")}
        assert members == committed | terms
        everything |= members
    assert _members(zips["loom-skills.zip"]) == everything


def test_the_zip_check_refuses_a_missing_a_changed_and_an_unexpected_file(tmp_path: Path) -> None:
    out = tmp_path / "skills"
    assert mod.main(["--check", "--zip", str(out)]) == 1  # nothing built yet
    assert mod.main(["--zip", str(out)]) == 0
    assert {p.name for p in out.iterdir()} == ZIPS
    assert mod.check(out) == []
    with zipfile.ZipFile(out / "loom-code.zip", "a") as z:
        z.writestr("loom-code/added.md", "x")
    (out / "loom-status.zip").unlink()
    (out / "notes.txt").write_text("x")
    assert mod.check(out) == [
        f"differs: {out / 'loom-code.zip'}",
        f"missing: {out / 'loom-status.zip'}",
        f"unexpected: {out / 'notes.txt'}",
    ]


def test_the_release_builds_checks_and_attaches_the_zips() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]

    def runs(job: str) -> list[str]:
        return [step.get("run", "") for step in jobs[job]["steps"]]

    assert f"python {SCRIPT} --zip release/skills" in runs("build")
    assert f"python {SCRIPT} --check --zip release/skills" in runs("verify")
    (publish,) = [s for s in jobs["github-release"]["steps"] if s.get("id") == "publish-release"]
    assert " release/skills/*.zip " in publish["run"]


def test_lint_and_ci_check_the_bundles() -> None:
    assert f"$(PYTHON) {SCRIPT} --check\n" in (ROOT / "Makefile").read_text()
    assert f"python {SCRIPT} --check\n" in (ROOT / ".github/workflows/ci.yml").read_text()


def test_the_docs_link_each_zip_a_release_attaches() -> None:
    page = (ROOT / "docs/features/integrations/standalone-skills.md").read_text()
    for name in ZIPS:
        url = f"https://github.com/ClickHouse/loom/releases/latest/download/{name}"
        assert url in page, name
