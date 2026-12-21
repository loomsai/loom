"""A frontmatter the YAML parser would expand, mistype or fail on is a refusal.

`SKILL.md`'s frontmatter is the one part of a package a parser reads. Each case here
is a document that loads into something other than what its author wrote, or that
raises: the check answers a refusal for it and never an error, and it still loads the
frontmatter of every skill folder in this repository.
"""

from __future__ import annotations

import pytest

from server.identity.domain import skill_format as sf
from tests.unit.tracked_files import ROOT, tracked

HEAD = "name: deploy-notes\ndescription: Use when deploying.\n"


def _refusals(frontmatter: str) -> list[tuple[str, int]]:
    report = sf.check_package([("SKILL.md", f"---\n{frontmatter}---\nBody.\n")])
    assert not report.ok or not report.refusals
    return [(r.code, r.line) for r in report.refusals]


def _codes(frontmatter: str) -> set[str]:
    return {code for code, _ in _refusals(frontmatter)}


def _alias_chain() -> str:
    """Nine levels of aliases, each naming the level before nine times: a few hundred
    bytes that a loader expands into 9**9 strings."""
    lines = ['a: &a ["x","x","x","x","x","x","x","x","x"]']
    for prev, name in zip("abcdefgh", "bcdefghi", strict=True):
        lines.append(f"{name}: &{name} [{','.join(['*' + prev] * 9)}]")
    return "\n".join(lines) + "\n"


def test_an_alias_chain_is_refused_before_anything_is_built() -> None:
    chain = _alias_chain()
    assert len(chain.encode()) < 400  # far under the size bound: only the shape rule stops it
    assert _refusals(chain) == [("frontmatter_shape", 2)]


def test_a_thousand_nested_brackets_are_a_refusal_not_an_error() -> None:
    # Refused on the parser's events at the depth bound: composing them would raise
    # RecursionError, after a parse whose cost grows with the square of the depth.
    for depth in (1000, 4000):
        nested = HEAD + "paths: " + "[" * depth + "]" * depth + "\n"
        assert _refusals(nested) == [("frontmatter_shape", 4)], depth
    at_bound = "[" * (sf.FRONTMATTER_DEPTH_MAX - 1) + "]" * (sf.FRONTMATTER_DEPTH_MAX - 1)
    assert _codes(HEAD + f"paths: {at_bound}\n") == {"frontmatter_value"}
    assert _codes(HEAD + f"paths: [{at_bound}]\n") == {"frontmatter_shape"}


@pytest.mark.parametrize(
    "line",
    ["license: 2001-99-99", "license: 2001-01-01 99:99:99", "license: " + "9" * 5000],
    ids=["bad-date", "bad-time", "5000-digit-integer"],
)
def test_a_value_the_loader_raises_on_is_unloadable(line: str) -> None:
    assert _codes(HEAD + line + "\n") == {"frontmatter_unloadable"}


def test_anchors_merge_keys_and_explicit_tags_are_refused() -> None:
    assert _codes(HEAD + "license: &l MIT\n") == {"frontmatter_shape"}
    assert _codes(HEAD + "metadata:\n  <<: {owner: docs}\n") == {"frontmatter_shape"}
    assert _codes(HEAD + "license: !!binary aGk=\n") == {"frontmatter_shape"}
    assert _codes(HEAD + "license: !!python/name:os.system x\n") == {"frontmatter_shape"}
    assert _codes(HEAD + "metadata: !custom {owner: docs}\n") == {"frontmatter_shape"}


def test_keys_that_collapse_or_are_not_strings_are_refused() -> None:
    # `1:` beside `true:` builds one key, and neither is a string.
    assert _refusals(HEAD + "1: a\ntrue: b\n") == [("frontmatter_shape", 4)]
    assert _codes(HEAD + "? [a, b]\n: c\n") == {"frontmatter_shape"}
    # A repeated key builds a mapping with the last value and no error.
    assert _refusals(HEAD + "license: MIT\nlicense: other\n") == [("frontmatter_shape", 5)]
    assert _refusals(HEAD + "metadata:\n  owner: a\n  owner: b\n") == [("frontmatter_shape", 6)]
    # The same key in two mappings is not a repeat.
    assert _codes(HEAD + "metadata:\n  name: a\n  description: b\n") == set()


def test_more_than_one_document_and_a_root_that_is_no_mapping_are_refused() -> None:
    assert _codes(HEAD + "--- \nlicense: MIT\n") == {"frontmatter_shape"}
    assert _codes("- name\n- description\n") == {"frontmatter_shape"}
    assert _codes("just text\n") == {"frontmatter_shape"}
    assert _codes("") == {"frontmatter_shape"}


def test_a_shape_refusal_says_once_what_the_frontmatter_holds() -> None:
    def message(frontmatter: str) -> str:
        (refusal,) = sf.check_package([("SKILL.md", f"---\n{frontmatter}---\n")]).refusals
        return refusal.message

    assert message("- name\n") == "SKILL.md line 2: the frontmatter holds no mapping at its root"
    assert message(HEAD + "license: &l MIT\n") == "SKILL.md line 4: the frontmatter holds an anchor"


def test_an_unquoted_colon_reports_its_line_and_says_to_quote() -> None:
    report = sf.check_package(
        [("SKILL.md", "---\nname: deploy-notes\ndescription: Use when: deploying\n---\n")]
    )
    (refusal,) = report.refusals
    assert (refusal.code, refusal.line) == ("frontmatter_unloadable", 3)
    assert "quote the value" in refusal.message and "SKILL.md line 3" in refusal.message
    assert (report.name, report.description) == ("", "")


def test_a_frontmatter_that_is_missing_or_too_large_is_refused_before_any_parse() -> None:
    missing = sf.check_package([("SKILL.md", "name: deploy-notes\n")])
    assert [r.code for r in missing.refusals] == ["frontmatter_missing"]
    unclosed = sf.check_package([("SKILL.md", "---\nname: deploy-notes\n")])
    assert [r.code for r in unclosed.refusals] == ["frontmatter_missing"]
    # Over the bound and not valid YAML: the size is answered, the parser never runs.
    large = HEAD + "license: [" + "x" * sf.FRONTMATTER_BYTES_MAX + "\n"
    assert _codes(large) == {"frontmatter_too_large"}
    fits = HEAD + "license: " + "x" * (sf.FRONTMATTER_BYTES_MAX - len(HEAD) - 10) + "\n"
    assert len(fits.encode()) == sf.FRONTMATTER_BYTES_MAX and _codes(fits) == set()


def test_host_keys_and_unknown_keys_are_refused_by_name() -> None:
    for key in sf.HOST_KEYS:
        report = sf.check_package([("SKILL.md", f"---\n{HEAD}{key}: x\n---\n")])
        (refusal,) = report.refusals
        assert refusal.code == "frontmatter_key" and f"`{key}`" in refusal.message, key
        assert refusal.line == 4
    assert _codes(HEAD + "version: 2\n") == {"frontmatter_key"}
    assert _refusals(HEAD + "model: a\nhooks: b\nversion: c\n") == [
        ("frontmatter_key", 4),
        ("frontmatter_key", 5),
        ("frontmatter_key", 6),
    ]


def test_every_allowed_key_is_accepted_and_those_outside_the_format_are_findings() -> None:
    extra = (
        "license: MIT\ncompatibility: any host\nmetadata:\n  owner: docs\n"
        'when_to_use: later\nargument-hint: "[file]"\narguments: [file, mode]\n'
        "disable-model-invocation: true\nuser-invocable: false\npaths: docs/**\n"
    )
    report = sf.check_package([("SKILL.md", f"---\n{HEAD}{extra}---\n")])
    assert report.ok, report.refusals
    assert {(f.code, f.line) for f in report.findings} == {
        ("key_not_in_format", line) for line in range(8, 14)
    }


@pytest.mark.parametrize(
    "frontmatter",
    [
        "description: Use when deploying.\n",
        "name: deploy-notes\n",
        "name: 7\ndescription: Use when deploying.\n",
        "name: deploy-notes\ndescription: [a, b]\n",
        'name: deploy-notes\ndescription: ""\n',
        HEAD.replace("Use when deploying.", "x" * (sf.DESCRIPTION_CHARS_MAX + 1)),
        HEAD + "compatibility: " + "x" * (sf.COMPATIBILITY_CHARS_MAX + 1) + "\n",
        HEAD + "license: 2\n",
        HEAD + "when_to_use: [a]\n",
        HEAD + "argument-hint: [file]\n",
        HEAD + "arguments: {a: b}\n",
        HEAD + "paths: [docs, 3]\n",
        HEAD + "metadata: owner\n",
        HEAD + "metadata:\n  owner: {team: docs}\n",
        HEAD + "metadata:\n  owners: [docs, sre]\n",
        HEAD + "metadata:\n  owner:\n",
        HEAD + "metadata:\n  owner: null\n",
        # YAML types an unquoted date as a date: none of a string, a number or a boolean.
        HEAD + "metadata:\n  released: 2024-05-01\n",
        HEAD + "disable-model-invocation: yes\n",
        HEAD + "disable-model-invocation: True\n",
        HEAD + 'user-invocable: "true"\n',
    ],
)
def test_a_value_of_the_wrong_kind_is_refused(frontmatter: str) -> None:
    assert _codes(frontmatter) == {"frontmatter_value"}


def test_a_key_written_with_no_value_is_empty_not_mistyped() -> None:
    """Fails when `name:` or `description:` with nothing after it, the editor's starter
    text, or another string key written so, is told to quote a value it does not have,
    or when an empty string, which is a value, is refused under `license`."""
    report = sf.check_package([("SKILL.md", "---\nname:\ndescription:\n---\n\n")])
    assert [r.message for r in report.refusals] == [
        "SKILL.md line 2: `name` is empty",
        "SKILL.md line 3: `description` is empty",
    ]
    # Any string key written with no value; an empty string is still a string there.
    blank = sf.check_package([("SKILL.md", f"---\n{HEAD}license:\n---\n\n")])
    assert [r.message for r in blank.refusals] == ["SKILL.md line 4: `license` is empty"]
    assert _codes(HEAD + 'license: ""\n') == set()


def test_values_at_their_bounds_are_accepted() -> None:
    at_bound = HEAD.replace("Use when deploying.", "x" * sf.DESCRIPTION_CHARS_MAX)
    assert _codes(at_bound) == set()
    assert _codes(HEAD + "compatibility: " + "x" * sf.COMPATIBILITY_CHARS_MAX + "\n") == set()
    assert _codes(HEAD + 'metadata:\n  internal: "true"\n  version: "1.10"\n') == set()
    assert _codes(HEAD + "paths:\n  - docs/**\n  - src/**\n") == set()


@pytest.mark.parametrize(
    "value",
    ["true", "1.2", "3", "docs", '"1.10"'],
    ids=["boolean", "float", "integer", "string", "quoted"],
)
def test_a_metadata_value_may_be_a_string_a_number_or_a_boolean(value: str) -> None:
    """The clients that load a skill read `internal: true` as a boolean, so a rule that
    takes strings only refuses a package they accept."""
    files = [("SKILL.md", f"---\n{HEAD}metadata:\n  key: {value}\n---\nBody.\n")]
    report = sf.check_package(files)
    assert report.ok and report.refusals == [] and report.findings == []
    # Accepted as written: the hash is of the file as sent.
    assert report.content_sha256 == sf.content_sha256(files)


def test_a_refused_metadata_value_says_what_is_accepted() -> None:
    for value in ("[docs, sre]", "{team: docs}", "null"):
        text = f"---\n{HEAD}metadata:\n  owner: {value}\n---\n"
        (refusal,) = sf.check_package([("SKILL.md", text)]).refusals
        assert refusal.message == (
            "SKILL.md line 4: `metadata` is not a map of string to a string, number or boolean; "
            "quote any other value"
        ), value


@pytest.mark.parametrize(
    "name", ["Deploy", "deploy_notes", "-deploy", "deploy-", "deploy--notes", "d" * 65, "déploy"]
)
def test_a_name_outside_the_format_is_invalid(name: str) -> None:
    assert _refusals(f"name: {name}\ndescription: Use when deploying.\n") == [("name_invalid", 2)]


def test_names_the_format_allows_are_accepted() -> None:
    for name in ("d", "deploy-notes-2", "d" * 64, '"7"'):
        assert _codes(f"name: {name}\ndescription: Use when deploying.\n") == set(), name


def test_a_frontmatter_with_windows_line_ends_loads() -> None:
    text = "---\r\nname: deploy-notes\r\ndescription: Use when deploying.\r\n---\r\nBody.\r\n"
    report = sf.check_package([("SKILL.md", text)])
    assert report.ok and report.name == "deploy-notes"


def test_the_frontmatter_of_every_repository_skill_loads() -> None:
    """The parse rules are strict; a skill this repository ships must still load."""
    skills = [p for p in tracked() if p.endswith("/SKILL.md")]
    assert len(skills) >= 30
    for path in skills:
        report = sf.check_package([("SKILL.md", (ROOT / path).read_text(encoding="utf-8"))])
        parse = {"frontmatter_missing", "frontmatter_too_large", "frontmatter_shape"}
        parse |= {"frontmatter_unloadable", "frontmatter_key", "name_invalid"}
        assert not parse & {r.code for r in report.refusals}, path
        assert report.name == path.split("/")[-2] and report.description, path
