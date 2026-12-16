"""Instruction-file drift linter: pure functions over text + a tree, and the drift of
the copies `loom instructions sync` generated, read from a commit."""

from __future__ import annotations

import argparse
import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest
from loom import cli

from server.cli import code_maintenance
from server.code.app.index.instructions_lint import (
    FileReport,
    LintReport,
    extract_refs,
    find_instruction_files,
    is_instruction_file,
    lint_repo,
    lint_text,
    render_report,
    select_targets,
    suggest_paths,
)
from server.code.domain.index import instruction_sync as sync
from server.settings import settings
from tests.unit.code_fixtures import repo_config

TREE = {
    "CLAUDE.md",
    ".claude/CLAUDE.md",
    ".claude/skills/review/SKILL.md",
    ".github/copilot-instructions.md",
    "src/Interpreters/executeQuery.cpp",
    "src/Core/Settings.cpp",
    "ci/jobs/scripts/private_sync_pr.py",
    "tests/ci/release.py",
    "README.md",
}


def test_instruction_files_are_the_ones_agents_read() -> None:
    assert is_instruction_file("CLAUDE.md")
    assert is_instruction_file(".claude/skills/review/SKILL.md")
    assert is_instruction_file(".github/copilot-instructions.md")
    assert is_instruction_file(".cursor/rules/style.mdc")
    assert not is_instruction_file("README.md")
    assert not is_instruction_file("src/Interpreters/executeQuery.cpp")
    assert find_instruction_files(TREE) == [
        ".claude/CLAUDE.md",
        ".claude/skills/review/SKILL.md",
        ".github/copilot-instructions.md",
        "CLAUDE.md",
    ]


def test_extract_refs_finds_paths_and_skips_placeholders_and_urls() -> None:
    text = "\n".join(
        [
            "Read src/Core/Settings.cpp and `./src/Interpreters/executeQuery.cpp`.",
            "See https://github.com/x/y/blob/main/docs/guide.md for more.",
            "Edit src/path/File.cpp or path/to/thing.py — illustrative.",
            "Version 26.1.2 is current.",
            "```bash",
            "python ci/jobs/private_sync_pr.py --check",
            "```",
            "`DB::IColumn::insert()` and `DB::Settings` are symbols.",
        ]
    )
    refs = extract_refs(text, symbols=True)
    by_kind = {(r.kind, r.value): r for r in refs}
    assert ("path", "src/Core/Settings.cpp") in by_kind
    assert ("path", "src/Interpreters/executeQuery.cpp") in by_kind
    # URL path segments, placeholders and version numbers are not refs
    assert not any(v.endswith("docs/guide.md") for k, v in by_kind if k == "path")
    assert ("path", "src/path/File.cpp") not in by_kind
    assert ("path", "path/to/thing.py") not in by_kind
    assert not any(v == "26.1.2" for k, v in by_kind if k == "path")
    # Code-block refs are kept and tagged, with the right line number
    blk = by_kind[("path", "ci/jobs/private_sync_pr.py")]
    assert blk.in_code_block and blk.line == 6
    assert ("symbol", "DB::IColumn::insert") in by_kind
    assert ("symbol", "DB::Settings") in by_kind


def test_lint_text_reports_missing_paths_with_move_suggestions() -> None:
    text = (
        "Run ci/jobs/private_sync_pr.py then tests/ci/auto_release.py; see src/Core/Settings.cpp."
    )
    rep = lint_text("CLAUDE.md", text, TREE)
    assert isinstance(rep, FileReport)
    assert rep.refs == 3
    stale = {f.ref.value: f for f in rep.stale}
    assert set(stale) == {"ci/jobs/private_sync_pr.py", "tests/ci/auto_release.py"}
    # moved file: same basename elsewhere is offered
    assert stale["ci/jobs/private_sync_pr.py"].suggestions == ["ci/jobs/scripts/private_sync_pr.py"]
    assert stale["tests/ci/auto_release.py"].suggestions == []


def test_lint_text_judges_only_resolved_symbols() -> None:
    text = "Call `DB::IColumn::insert` not `DB::Gone::away`; `Other::thing` unknown."
    rep = lint_text(
        "AGENTS.md",
        text,
        TREE,
        symbol_exists={"DB::IColumn::insert": True, "DB::Gone::away": False},
    )
    assert [f.ref.value for f in rep.stale] == ["DB::Gone::away"]


def test_suggest_paths_prefers_shared_directory_prefix() -> None:
    tree = {"a/b/x.py", "z/x.py", "a/x.py", "q/r/s/x.py"}
    assert suggest_paths("a/b/c/x.py", tree, limit=2) == ["a/b/x.py", "a/x.py"]


def test_render_report_summarises_and_lists_stale() -> None:
    rep = LintReport(
        head="abcdef1234567890",
        files=[
            lint_text("CLAUDE.md", "see tests/ci/auto_release.py", TREE),
            lint_text("AGENTS.md", "see src/Core/Settings.cpp", TREE),
        ],
    )
    out = render_report(rep, stale_only=True)
    assert out.startswith("instruction files: 2 ·")
    assert "stale refs: 1" in out
    assert "tests/ci/auto_release.py:1" in out
    assert "AGENTS.md" not in out  # clean file hidden under stale_only
    assert rep.to_dict()["stale_refs"] == 1


def test_skill_relative_paths_resolve_and_runtime_artefacts_are_ignored() -> None:
    tree = {
        ".claude/skills/perf/SKILL.md",
        ".claude/skills/perf/scripts/perf_api.py",
        ".claude/skills/perf/references/ci-api.md",
        "src/Core/Settings.cpp",
        "cmake/CMakeLists.txt",
    }
    text = "\n".join(
        [
            "Run scripts/perf_api.py, read references/ci-api.md, then scripts/gone.py.",
            "Output lands in tmp/perf-output.tsv and left/server.log.",
            "```",
            "cmake -DFOO=ON -Dcmake/CMakeLists.txt src/Core/Settings.cpp",
            "```",
        ]
    )
    rep = lint_text(".claude/skills/perf/SKILL.md", text, tree)
    # 3 skill-relative refs + src/Core/Settings.cpp counted; tmp/ and left/
    # are runtime artefacts, and a path glued to a flag (-Dcmake/...) is not
    # extracted at all rather than surfacing as "-cmake/CMakeLists.txt".
    assert rep.refs == 4
    assert [f.ref.value for f in rep.stale] == ["scripts/gone.py"]
    assert all(not r.value.startswith("-") for r in extract_refs(text))


def test_select_targets_adds_glob_matches_to_instruction_files() -> None:
    tree = TREE | {"docs/en/intro.md", "docs/en/ops/backup.md", "docs/img/a.png"}
    assert select_targets(tree) == find_instruction_files(tree)
    got = select_targets(tree, ["docs/*.md"])
    assert "docs/en/intro.md" in got and "docs/en/ops/backup.md" in got
    assert "docs/img/a.png" not in got and "CLAUDE.md" in got


# --- the copies `loom instructions sync` generated

RULES = "# Rules\n\nRead src/Core/Settings.cpp, not src/Gone/away.cpp."
CLEAN = "# Rules\n\nRead src/Core/Settings.cpp."  # no stale reference: only drift fails
CONFIG = '# Written by loom instructions sync.\nclients = ["copilot", "gemini"]\n'
COPILOT = ".github/copilot-instructions.md"
CURSOR = ".cursor/rules/loom-sync.mdc"
RUN = "Run: loom instructions sync --apply"
SETUP = (
    "<!-- loom:start (managed by Loom setup: edits here are overwritten) -->\n\n## Loom\n\n"
    "- Use the index.\n\n<!-- loom:end -->"
)
QUOTED = f"A copy opens with a `{sync.SYNC_PREFIX}` line; edit its source.\n"


def _copy(body: str = RULES) -> str:
    return f"{sync.block_text('AGENTS.md', body)}\n"


def _commit(tmp_path: Path, files: dict[str, str]) -> Any:
    """A clone whose branch tip holds `files`; its working tree is left as committed."""
    work = tmp_path / "w"
    for rel, text in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text(text)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(work), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q")
    git("add", "-A")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c")
    return repo_config(git_dir=str(work / ".git"), git_branch=git("branch", "--show-current"))


def _repo(tmp_path: Path, **files: str) -> Any:
    tree = {
        "AGENTS.md": f"{RULES}\n",
        ".loom/instructions.toml": CONFIG,
        "src/Core/Settings.cpp": "int x;\n",
    }
    return _commit(tmp_path, {**tree, **files})


def _drift(report: LintReport) -> dict[str, list[tuple[str, str]]]:
    return {f.path: [(d.kind, d.message) for d in f.drift] for f in report.files if f.drift}


def _lint_exit(monkeypatch: pytest.MonkeyPatch, cfg: Any, *, fail_on_stale: bool) -> int:
    """`loom code lint-instructions` over `cfg`: the exit code."""
    monkeypatch.setattr(code_maintenance, "_repo_cfg", lambda args: cfg)
    monkeypatch.setattr(code_maintenance, "_local_entry", lambda entry: entry)
    args = argparse.Namespace(
        symbols=False, file=[], glob=[], json=False, all=False, fail_on_stale=fail_on_stale
    )
    return asyncio.run(code_maintenance._lint_instructions(args))


def test_lint_repo_reads_config_and_source_at_head(tmp_path: Path) -> None:
    cfg = _repo(tmp_path, **{COPILOT: _copy(), "GEMINI.md": f"# Mine\n\n{_copy('Older.')}"})
    # The working tree does not count: the lint reads the branch tip.
    (tmp_path / "w/AGENTS.md").write_text("Changed, not committed.\n")
    (tmp_path / "w/.loom/instructions.toml").write_text('clients = ["cursor"]\n')
    report = asyncio.run(lint_repo(cfg))
    older = sync.digest("Older.")
    assert _drift(report) == {
        "GEMINI.md": [("stale", f"stale (AGENTS.md changed since sha256:{older}). {RUN}")]
    }
    assert report.drift_count == 1


def test_lint_repo_reads_each_blob_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The source and the targets the loop lints are not read again for their drift."""
    from server.code.app.index import gitrepo

    cfg = _repo(tmp_path, **{COPILOT: _copy(), "GEMINI.md": f"# Mine\n\n{_copy()}"})
    read: list[str] = []
    show_file = gitrepo.show_file

    async def counted(git_dir: str, sha: str, path: str, **kw: Any) -> bytes | None:
        read.append(path)
        return await show_file(git_dir, sha, path, **kw)

    monkeypatch.setattr(gitrepo, "show_file", counted)
    report = asyncio.run(lint_repo(cfg))
    assert _drift(report) == {}
    assert sorted(read) == sorted(set(read))
    assert {"AGENTS.md", "GEMINI.md", COPILOT} <= set(read)


def test_drift_is_reported_per_file_with_its_message(tmp_path: Path) -> None:
    edited = _copy().replace("not src", "never src")
    cfg = _repo(tmp_path, **{COPILOT: edited, "CLAUDE.md": f"# Mine\n\n{_copy()}"})
    report = asyncio.run(lint_repo(cfg))
    assert _drift(report) == {
        "CLAUDE.md": [
            (
                "orphan",
                "a generated block that .loom/instructions.toml does not name. Delete it, or "
                "add the client: loom instructions sync --client claude-code,copilot,gemini "
                "--apply",
            )
        ],
        COPILOT: [
            (
                "edited",
                "the generated block was edited by hand. Move the change into AGENTS.md, "
                "then run: loom instructions sync --apply",
            )
        ],
        "GEMINI.md": [("missing", f"no generated block. {RUN}")],
    }
    only = asyncio.run(lint_repo(cfg, files=[COPILOT]))
    assert [f.path for f in only.files] == [COPILOT] and only.drift_count == 1


@pytest.mark.parametrize(
    ("files", "path", "message"),
    [
        (
            {".loom/instructions.toml": 'clients = "copilot"\n'},
            ".loom/instructions.toml",
            ".loom/instructions.toml: clients is not a list of strings; fix it, or name the "
            "clients again: loom instructions sync --client <clients> --apply",
        ),
        (
            # The lint cannot read the clone's config, which is no file of the tree.
            {".loom/instructions.toml": 'source = ".git/config"\nclients = ["copilot"]\n'},
            ".loom/instructions.toml",
            '.loom/instructions.toml: the source ".git/config" must be a file inside the '
            'repository and outside .git, written with "/" and without "..", colons, spaces, '
            "parentheses or control characters; fix it, or name the clients again: loom "
            "instructions sync --client <clients> --apply",
        ),
        (
            {"AGENTS.md": f"{CLEAN}\n\n{SETUP}\n\n{SETUP}\n"},
            "AGENTS.md",
            "AGENTS.md holds 2 Loom setup blocks; delete all but one",
        ),
        (
            {
                CURSOR: "---\nalwaysApply: true\n---\n\nTheirs.\n",
                ".loom/instructions.toml": 'clients = ["copilot", "cursor", "gemini"]\n',
            },
            CURSOR,
            sync.FOREIGN_MDC,
        ),
    ],
    ids=["config-does-not-parse", "source-in-git", "source-refused", "foreign-cursor-file"],
)
def test_a_file_the_command_refuses_is_drift_on_that_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str],
    path: str,
    message: str,
) -> None:
    copies = {"AGENTS.md": f"{CLEAN}\n", COPILOT: _copy(CLEAN), "GEMINI.md": _copy(CLEAN)}
    cfg = _repo(tmp_path, **{**copies, **files})
    report = asyncio.run(lint_repo(cfg))
    kind = "foreign" if path == CURSOR else "malformed"
    assert (_drift(report), report.stale_count) == ({path: [(kind, message)]}, 0)
    assert _lint_exit(monkeypatch, cfg, fail_on_stale=True) == 1


def test_a_configured_target_missing_from_the_tree_is_drift(tmp_path: Path) -> None:
    config = 'clients = ["copilot", "cursor"]\n'
    cfg = _repo(tmp_path, **{COPILOT: _copy(), ".loom/instructions.toml": config})
    report = asyncio.run(lint_repo(cfg))
    missing = [f for f in report.files if f.path == CURSOR]
    assert [(f.tokens, f.refs, f.stale) for f in missing] == [(0, 0, [])]
    assert _drift(report) == {CURSOR: [("missing", f"no generated block. {RUN}")]}
    # AGENTS.md and the Copilot file: a report of drift alone is no instruction file.
    assert (len(report.files), report.to_dict()["instruction_files"]) == (3, 2)
    assert render_report(report).startswith("instruction files: 2 ·")


def test_refs_inside_a_generated_block_are_not_linted_twice(tmp_path: Path) -> None:
    copy = f"# Mine\n\n{_copy()}\nAfter it: src/Gone/later.cpp\n"
    cfg = _repo(tmp_path, **{COPILOT: copy, "GEMINI.md": _copy()})
    files = {f.path: f for f in asyncio.run(lint_repo(cfg)).files}
    assert [f.ref.value for f in files["AGENTS.md"].stale] == ["src/Gone/away.cpp"]
    stale = files[COPILOT].stale
    assert [(f.ref.value, f.ref.line) for f in stale] == [("src/Gone/later.cpp", 11)]
    assert files[COPILOT].tokens == len(copy) // 4
    assert (files["GEMINI.md"].refs, files["GEMINI.md"].stale) == (0, [])


def test_a_copy_reports_its_references_when_the_run_does_not_lint_its_source(
    tmp_path: Path,
) -> None:
    rules = "docs/rules.md"
    config = f'source = "{rules}"\nclients = ["copilot"]\n'
    copy = f"{sync.block_text(rules, RULES)}\n"
    files = {rules: f"{RULES}\n", COPILOT: copy, ".loom/instructions.toml": config}
    cfg = _repo(tmp_path, **files)

    def stale(**kwargs: Any) -> dict[str, list[str]]:
        report = asyncio.run(lint_repo(cfg, **kwargs))
        assert report.drift_count == 0
        return {f.path: [x.ref.value for x in f.stale] for f in report.files if f.stale}

    # AGENTS.md still holds RULES, and is no source here.
    assert stale() == {"AGENTS.md": ["src/Gone/away.cpp"], COPILOT: ["src/Gone/away.cpp"]}
    assert stale(globs=["docs/*.md"]) == {
        "AGENTS.md": ["src/Gone/away.cpp"],
        rules: ["src/Gone/away.cpp"],
    }
    assert stale(files=[COPILOT]) == {COPILOT: ["src/Gone/away.cpp"]}


@pytest.mark.parametrize(
    ("links", "files", "copy"),
    [
        # Claude Code reads the text of the file the link names, so it skips AGENTS.md.
        ({".claude/CLAUDE.md": "../docs/team.md"}, {"docs/team.md": "# Team\n"}, True),
        # The text of AGENTS.md: a CLAUDE.md that holds it needs no copy.
        ({".claude/CLAUDE.md": "../AGENTS.md"}, {}, False),
        ({".claude/CLAUDE.md": "../docs/gone.md"}, {}, False),
        # A link that leaves the repository, a second link and a linked folder are not
        # followed: what Claude Code reads there may be text.
        ({".claude/CLAUDE.md": "../../outside.md"}, {}, True),
        (
            {".claude/CLAUDE.md": "../docs/link.md", "docs/link.md": "team.md"},
            {"docs/team.md": "# Team\n"},
            True,
        ),
        ({".claude": "config"}, {"config/CLAUDE.md": "# Team\n"}, True),
    ],
    ids=["team-rules", "agents-md", "dangling", "outside", "second-link", "linked-folder"],
)
def test_a_linked_claude_md_decides_as_the_command_reads_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    links: dict[str, str],
    files: dict[str, str],
    copy: bool,
) -> None:
    work = tmp_path / "w"
    for link, target in links.items():
        (work / link).parent.mkdir(parents=True, exist_ok=True)
        (work / link).symlink_to(target)
    config = 'clients = ["claude-code"]\n'
    cfg = _repo(tmp_path, **{"AGENTS.md": f"{CLEAN}\n", ".loom/instructions.toml": config, **files})
    missing = {"CLAUDE.md": [("missing", f"no generated block. {RUN}")]}
    assert _drift(asyncio.run(lint_repo(cfg))) == (missing if copy else {})
    assert _lint_exit(monkeypatch, cfg, fail_on_stale=True) == copy
    assert cli.main(["instructions", "sync", "--check", "--root", str(work)]) == copy


@pytest.mark.parametrize(
    ("links", "files", "path"),
    [
        ({COPILOT: "../AGENTS.md"}, {}, COPILOT),
        (
            {"CLAUDE.md": "AGENTS.md"},
            {".loom/instructions.toml": 'clients = ["claude-code"]\n'},
            "CLAUDE.md",
        ),
        ({"AGENTS.md": "RULES.md"}, {"RULES.md": f"{CLEAN}\n"}, "AGENTS.md"),
        (
            {".loom/instructions.toml": "../config.toml"},
            {"config.toml": CONFIG},
            ".loom/instructions.toml",
        ),
        ({".github": "shared"}, {"shared/copilot-instructions.md": _copy(CLEAN)}, COPILOT),
    ],
    ids=["configured-target", "claude-md-to-agents-md", "source", "config", "linked-folder"],
)
def test_a_link_the_command_refuses_is_drift_with_its_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    links: dict[str, str],
    files: dict[str, str],
    path: str,
) -> None:
    work = tmp_path / "w"
    for link, target in links.items():
        (work / link).parent.mkdir(parents=True, exist_ok=True)
        (work / link).symlink_to(target)
    tree = {
        "AGENTS.md": f"{CLEAN}\n",
        ".loom/instructions.toml": CONFIG,
        COPILOT: _copy(CLEAN),
        "GEMINI.md": _copy(CLEAN),
        "src/Core/Settings.cpp": "int x;\n",
        **files,
    }
    # A link takes the place of the file, or of the folder, it stands for.
    kept = {rel: text for rel, text in tree.items() if not set(links) & {rel, rel.split("/")[0]}}
    cfg = _commit(tmp_path, kept)
    line = sync.link_refused(path)
    assert _drift(asyncio.run(lint_repo(cfg))) == {path: [("link", line)]}
    assert _lint_exit(monkeypatch, cfg, fail_on_stale=True) == 1
    capsys.readouterr()
    assert cli.main(["instructions", "sync", "--check", "--root", str(work)]) == 2
    assert capsys.readouterr().err == f"loom instructions: {line}\n"


def test_to_dict_and_render_report_carry_drift() -> None:
    drift = sync.Drift("stale", f"stale (AGENTS.md changed since sha256:0123456789ab). {RUN}")
    report = LintReport(
        head="abcdef1234567890",
        files=[FileReport(path=COPILOT, tokens=10, refs=0, drift=[drift])],
    )
    assert report.to_dict()["drift_findings"] == 1
    assert report.to_dict()["files"][0]["drift"] == [{"kind": "stale", "message": drift.message}]
    assert render_report(report, stale_only=True).split("\n") == [
        "instruction files: 1 · tokens: 10 · stale refs: 0 · drift: 1 · head abcdef123456",
        f"  {COPILOT}  (10 tok, 0 refs, 0 stale, 1 drift)",
        f"    - drift stale: {drift.message}",
    ]


@pytest.mark.parametrize(("fail_on_stale", "code"), [(True, 1), (False, 0)])
def test_fail_on_stale_exits_1_on_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fail_on_stale: bool,
    code: int,
) -> None:
    files = {"AGENTS.md": f"{CLEAN}\n", COPILOT: _copy(CLEAN), "GEMINI.md": _copy("Older.")}
    cfg = _repo(tmp_path, **files)
    assert _lint_exit(monkeypatch, cfg, fail_on_stale=fail_on_stale) == code
    assert "    - drift stale: stale (AGENTS.md changed since" in capsys.readouterr().out


def test_a_repository_without_a_config_has_no_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The AGENTS.md Codex setup writes into a repository without one holds only the setup
    # block, which renders to nothing; with no client configured it is not rendered.
    cfg = _commit(tmp_path, {"AGENTS.md": f"{SETUP}\n", "CLAUDE.md": f"# Mine\n\n{QUOTED}"})
    assert asyncio.run(lint_repo(cfg)).drift_count == 0
    assert _lint_exit(monkeypatch, cfg, fail_on_stale=True) == 0


def test_only_an_instruction_file_holds_a_copy_and_quoting_the_markers_is_no_drift(
    tmp_path: Path,
) -> None:
    example = f"# The format\n\n```markdown\n{_copy()}```\n"
    files = {
        COPILOT: _copy(),
        "GEMINI.md": _copy(),
        "docs/format.md": example,
        "docs/mention.md": QUOTED,
        ".claude/rules/sync.md": QUOTED,
        ".claude/rules/copied.md": f"# Copied\n\n{_copy()}",
    }
    report = asyncio.run(lint_repo(_repo(tmp_path, **files), globs=["docs/*.md"]))
    orphan = "a generated block in a file that is no client's target. Delete it"
    assert _drift(report) == {".claude/rules/copied.md": [("orphan", orphan)]}
    # A page's example is its own text, so its references are linted there.
    stale = {f.path: [x.ref.value for x in f.stale] for f in report.files if f.stale}
    assert stale == {"AGENTS.md": ["src/Gone/away.cpp"], "docs/format.md": ["src/Gone/away.cpp"]}


def test_a_target_over_the_cap_is_not_linted_and_has_no_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _repo(tmp_path, **{COPILOT: _copy(), "GEMINI.md": _copy() + "\nFiller.\n" * 100})
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", len(_copy()) + 10)
    report = asyncio.run(lint_repo(cfg))
    gemini = next(f for f in report.files if f.path == "GEMINI.md")
    assert (gemini.skipped, gemini.drift, report.drift_count) == (
        "over code_ingest_max_file_bytes",
        [],
        0,
    )
    assert "  GEMINI.md  (not linted: over code_ingest_max_file_bytes)" in render_report(
        report
    ).split("\n")


@pytest.mark.parametrize("source", ["AGENTS.md", "docs/rules.md"], ids=["target", "page"])
def test_a_source_over_the_cap_leaves_its_copies_their_references_and_no_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """The lint does not read a source over the cap, so each copy reports the references
    the source would have, and how a configured copy differs from the source is unknown:
    only a block no client takes is drift. The source's line says why, even when it is
    none of the run's files."""
    # The copies leave Loom's setup block out, so the source is longer than any of them.
    setup = "<!-- loom:start -->\n" + "- Use the index.\n" * 40 + "<!-- loom:end -->\n"
    copy = f"{sync.block_text(source, RULES)}\n"
    orphan = f"# Mine\n\n{copy}"
    config = f'source = "{source}"\nclients = ["copilot", "gemini"]\n'
    files = {source: f"{RULES}\n\n{setup}", COPILOT: copy, "GEMINI.md": copy}
    cfg = _repo(tmp_path, **files, **{"CLAUDE.md": orphan, ".loom/instructions.toml": config})
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", len(orphan) + 10)
    report = asyncio.run(lint_repo(cfg))
    # A source outside the run's files is no instruction file of it.
    page = source != "AGENTS.md"
    assert {f.path: f.drift_only for f in report.files if f.skipped} == {source: page}
    line = f"  {source}  (not linted: over code_ingest_max_file_bytes)"
    assert line in render_report(report).split("\n")
    stale = {f.path: [x.ref.value for x in f.stale] for f in report.files if f.stale}
    # The default AGENTS.md is no source on a page's run, and holds the stale reference.
    holders = ("CLAUDE.md", COPILOT, "GEMINI.md") + (("AGENTS.md",) if page else ())
    assert stale == {path: ["src/Gone/away.cpp"] for path in holders}
    assert _drift(report) == {
        "CLAUDE.md": [
            (
                "orphan",
                "a generated block that .loom/instructions.toml does not name. Delete it, or "
                "add the client: loom instructions sync --client claude-code,copilot,gemini "
                "--apply",
            )
        ]
    }
    linted = [f.path for f in report.files if not f.drift_only]
    assert linted == sorted(linted)
    # A run over one copy still says why that copy shows no drift.
    only = asyncio.run(lint_repo(cfg, files=[COPILOT]))
    assert [(f.path, f.skipped) for f in only.files] == [
        (COPILOT, ""),
        (source, "over code_ingest_max_file_bytes"),
    ]
