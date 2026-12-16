"""scripts/release/reviewed_notes.sh, which reads the merged release pull
request's notes for release.yml, run with a stub `gh` (which applies the
script's own `--jq` filter) and `git`."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/release/reviewed_notes.sh"
JOBS = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
NOTES = "### Highlights\n\n- One thing.\n"
SECTION = f"## Release notes for v1.4.0\n\n{NOTES}\n<!-- end release notes -->"
TEMPLATE = "\n\n### Tests\n\nRan the tests.\n\n### Checklist\n\n- [x] Signed off.\n"
CALL = (
    'scripts/release/reviewed_notes.sh "${VERSION%%-*}" "$PRERELEASE" '
    '"$RUNNER_TEMP/reviewed-release-notes.md"'
)

pytestmark = pytest.mark.skipif(
    not (shutil.which("bash") and shutil.which("jq")), reason="the script runs under bash with jq"
)


def run_script(
    tmp: Path,
    body: str,
    *,
    title: str = "Release 1.4.0",
    prerelease: str = "false",
    in_history: bool = True,
    others: tuple[dict[str, object], ...] = (),
) -> tuple[subprocess.CompletedProcess[str], str]:
    stubs = tmp / "bin"
    stubs.mkdir(parents=True)
    pulls = tmp / "pulls.json"
    pull = {
        "title": title,
        "body": body,
        "mergeCommit": {"oid": "a" * 40},
        "isCrossRepository": False,
    }
    pulls.write_text(json.dumps([*others, pull]))
    gh = 'while [ $# -gt 0 ]; do [ "$1" = --jq ] && { shift; f=$1; }; shift; done\n'
    (stubs / "gh").write_text(f'#!/bin/sh\n{gh}jq -c "$f" "{pulls}"\n')
    (stubs / "git").write_text(f"#!/bin/sh\nexit {0 if in_history else 1}\n")
    for stub in ("gh", "git"):
        (stubs / stub).chmod(0o755)
    out = tmp / "notes.md"
    done = subprocess.run(
        ["bash", str(SCRIPT), "1.4.0", prerelease, str(out)],
        env={
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "ClickHouse/loom",
            "TMPDIR": str(tmp),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return done, out.read_text()


def test_the_notes_end_at_the_marker_and_leave_the_template_after_it_out(tmp_path: Path) -> None:
    done, notes = run_script(tmp_path, f"### Why\n\nA release.\n\n{SECTION}{TEMPLATE}")
    assert done.returncode == 0, done.stdout
    assert notes == f"\n{NOTES}\n"


def test_headings_and_comments_inside_the_section_are_part_of_the_notes(tmp_path: Path) -> None:
    notes = f"{NOTES}\n## Upgrade first\n\n<!-- checked -->\n- Then this.\n"
    done, read = run_script(
        tmp_path, f"## Release notes for v1.4.0\n\n{notes}\n<!-- end release notes -->{TEMPLATE}"
    )
    assert done.returncode == 0, done.stdout
    assert read == f"\n{notes}\n"


def test_a_body_with_crlf_line_ends_reads_the_same_notes(tmp_path: Path) -> None:
    done, notes = run_script(tmp_path, (SECTION + TEMPLATE).replace("\n", "\r\n"))
    assert done.returncode == 0, done.stdout
    assert notes == f"\n{NOTES}\n"


def test_a_long_body_after_the_marker_is_read_from_a_file(tmp_path: Path) -> None:
    """awk stops at the marker; the body is a file, so no writer is left to fail."""
    done, notes = run_script(tmp_path, SECTION + TEMPLATE * 20_000)
    assert done.returncode == 0, done.stderr
    assert notes == f"\n{NOTES}\n"


@pytest.mark.parametrize(
    ("body", "title", "in_history"),
    [
        (SECTION.removesuffix("<!-- end release notes -->") + TEMPLATE, "Release 1.4.0", True),
        (SECTION, "Release 1.4.0 (notes)", True),
        (SECTION, "Release 1.4.0", False),
    ],
    ids=["no end marker", "another title", "merged outside the tag's history"],
)
def test_a_final_without_reviewed_notes_fails_and_a_candidate_warns(
    tmp_path: Path, body: str, title: str, in_history: bool
) -> None:
    final, notes = run_script(tmp_path / "final", body, title=title, in_history=in_history)
    assert final.returncode == 1
    assert "::error::No reviewed release notes for v1.4.0" in final.stdout
    assert notes == ""
    candidate, notes = run_script(
        tmp_path / "rc", body, title=title, in_history=in_history, prerelease="true"
    )
    assert candidate.returncode == 0, candidate.stdout
    assert "::warning::No reviewed release notes for v1.4.0" in candidate.stdout
    assert notes == ""


@pytest.mark.parametrize(
    ("other", "read"),
    [
        ({"isCrossRepository": True}, True),
        ({"isCrossRepository": False}, False),
    ],
    ids=["a fork's pull request retitled after merge", "two from this repository"],
)
def test_only_one_pull_request_from_this_repository_gives_the_notes(
    tmp_path: Path, other: dict[str, object], read: bool
) -> None:
    """A title can be edited after merge: a fork's pull request so titled is not
    read, and two from this repository give none, so a final fails."""
    forged = {
        "title": "Release 1.4.0",
        "body": SECTION.replace("One thing", "Forged"),
        "mergeCommit": {"oid": "b" * 40},
    }
    done, notes = run_script(tmp_path, SECTION, others=({**forged, **other},))
    assert (done.returncode == 0) == read, done.stdout
    assert notes == (f"\n{NOTES}\n" if read else "")


def test_a_tags_first_run_checks_the_notes_before_any_image_is_tagged() -> None:
    """The version job runs before every build and tag job; a dispatch on the
    tag (a recovery) skips the check, and github-release reads the notes."""
    (early,) = [s for s in JOBS["version"]["steps"] if s.get("run") == CALL]
    assert early["if"] == "github.event_name == 'push'"
    assert JOBS["version"]["permissions"]["pull-requests"] == "read"
    (read,) = [s for s in JOBS["github-release"]["steps"] if s.get("run") == CALL]
    assert read["if"] == "steps.existing.outputs.release == 'false'"


BODY = ROOT / "scripts/release/release_body.sh"
COMPARE = "**Full Changelog**: https://github.com/ClickHouse/loom/compare/v1.3.0...v1.4.0"


def run_body(tmp: Path, notes: str, generated: str, previous: str = "v1.3.0") -> tuple[str, str]:
    stubs = tmp / "bin"
    stubs.mkdir()
    (tmp / "generated.md").write_text(generated)
    (stubs / "gh").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > "{tmp}/args"\ncat "{tmp}/generated.md"\n'
    )
    (stubs / "gh").chmod(0o755)
    (tmp / "notes.md").write_text(notes)
    subprocess.run(
        ["bash", str(BODY), str(tmp / "notes.md"), str(tmp / "body.md")],
        env={
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "ClickHouse/loom",
            "GITHUB_REF_NAME": "v1.4.0",
            "PREVIOUS_TAG": previous,
        },
        check=True,
    )
    return (tmp / "body.md").read_text(), (tmp / "args").read_text()


def test_the_release_body_puts_the_reviewed_notes_above_the_generated_ones(tmp_path: Path) -> None:
    generated = f"## What's Changed\n* One change in #1\n\n{COMPARE}"
    body, args = run_body(tmp_path, f"\n{NOTES}", generated)
    assert body == f"\n{NOTES}\n{generated}\n"
    assert "tag_name=v1.4.0\n" in args and "previous_tag_name=v1.3.0\n" in args


def test_a_release_without_reviewed_notes_or_a_previous_final_takes_the_generated_ones(
    tmp_path: Path,
) -> None:
    body, args = run_body(tmp_path, "", "## What's Changed\n* One change", previous="")
    assert body == "## What's Changed\n* One change\n"
    assert "previous_tag_name" not in args


def test_a_release_body_over_githubs_limit_keeps_the_compare_link_of_the_generated_list(
    tmp_path: Path,
) -> None:
    generated = (
        "## What's Changed\n" + "* A change by someone in a pull request\n" * 4000 + f"\n{COMPARE}"
    )
    body, _ = run_body(tmp_path, f"\n{NOTES}", generated)
    assert body == f"\n{NOTES}\n{COMPARE}\n"


def test_the_release_body_fails_when_github_generates_no_notes(tmp_path: Path) -> None:
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "gh").write_text("#!/bin/sh\necho 'HTTP 502' >&2\nexit 1\n")
    (stubs / "gh").chmod(0o755)
    (tmp_path / "notes.md").write_text(NOTES)
    done = subprocess.run(
        ["bash", str(BODY), str(tmp_path / "notes.md"), str(tmp_path / "body.md")],
        env={
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "ClickHouse/loom",
            "GITHUB_REF_NAME": "v1.4.0",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode != 0
    assert not (tmp_path / "body.md").exists()


def test_the_release_is_created_with_the_assembled_body() -> None:
    (create,) = [
        s
        for s in JOBS["github-release"]["steps"]
        if s.get("name") == "Create or update the release with notes and files"
    ]
    body = '"$RUNNER_TEMP/release-body.md"'
    assert (
        f'scripts/release/release_body.sh "$RUNNER_TEMP/reviewed-release-notes.md" {body}'
        in create["run"]
    )
    assert f"--notes-file {body}" in create["run"]
    assert "--generate-notes" not in create["run"]
