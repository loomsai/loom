"""A package's content hash depends on its files and on nothing else.

The hash names a package wherever it is compared: a check, a later save, a client's
lock file. `tests/fixtures/skill_manifest.json` holds one package with its manifest and
hash, written from the documented construction with `hashlib` alone; the server's rule
and the SDK's folder reader (tests/unit/test_sdk_skill_folder.py) are both held to it.
"""

from __future__ import annotations

import hashlib
import json
import random

from server.identity.domain import skill_format as sf
from tests.unit.tracked_files import ROOT

FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "skill_manifest.json").read_text("utf-8"))
FILES = [(f["path"], f["text"]) for f in FIXTURE["files"]]


def test_the_fixture_is_the_documented_construction() -> None:
    manifest = "".join(
        f"{hashlib.sha256(text.encode()).hexdigest()}  {path}\n"
        for path, text in sorted(FILES, key=lambda f: f[0].encode())
    )
    assert manifest == FIXTURE["manifest"]
    assert hashlib.sha256(manifest.encode()).hexdigest() == FIXTURE["content_sha256"]
    # The fixture pins the sort: by UTF-8 bytes, where UTF-16 code units order it otherwise.
    paths = [path for path, _ in FILES]
    assert paths == sorted(paths, key=lambda p: p.encode("utf-8"))
    assert paths != sorted(paths, key=lambda p: p.encode("utf-16-be"))


def test_the_hash_is_the_fixtures_and_does_not_depend_on_input_order() -> None:
    assert sf.content_sha256(FILES) == FIXTURE["content_sha256"]
    report = sf.check_package(FILES)
    assert report.ok and report.content_sha256 == FIXTURE["content_sha256"]
    shuffled = list(FILES)
    random.Random(7).shuffle(shuffled)
    assert shuffled != FILES
    assert sf.check_package(shuffled).content_sha256 == FIXTURE["content_sha256"]
    assert sf.check_package(list(reversed(FILES))).content_sha256 == FIXTURE["content_sha256"]


def test_a_changed_byte_or_a_moved_file_changes_the_hash() -> None:
    path, text = FILES[-1]
    assert sf.content_sha256([*FILES[:-1], (path, text + " ")]) != FIXTURE["content_sha256"]
    assert (
        sf.content_sha256([*FILES[:-1], ("references/moved.md", text)]) != FIXTURE["content_sha256"]
    )
    # Two files that trade texts are not the same package.
    (p1, t1), (p2, t2) = FILES[0], FILES[1]
    assert sf.content_sha256([(p1, t2), (p2, t1), *FILES[2:]]) != FIXTURE["content_sha256"]


def test_no_hash_is_answered_when_a_path_rule_refused() -> None:
    for extra in ("../up.md", "skill.MD", ".hidden.md", "hooks/run.md"):
        report = sf.check_package([*FILES, (extra, "x")])
        assert not report.ok and report.content_sha256 == "", extra
    # A refusal that is not about a path keeps the hash: the files are still one set.
    refused = sf.check_package([*FILES, ("run.sh", "x")])
    assert not refused.ok and refused.content_sha256 == sf.content_sha256([*FILES, ("run.sh", "x")])
