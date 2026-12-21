"""Each package rule refuses what it names and leaves its near miss alone.

One case per refusal code with its negative: a rule that misses lets a package in, and
one that refuses too much turns away ordinary skills.
"""

from __future__ import annotations

import sys
import unicodedata

import pytest

from server.identity.domain import skill_format as sf

SKILL = "---\nname: deploy-notes\ndescription: Use when deploying.\n---\n\nSteps.\n"


def _codes(files: list[tuple[str, str]]) -> set[str]:
    return {r.code for r in sf.check_package(files).refusals}


def _findings(files: list[tuple[str, str]]) -> set[str]:
    return {f.code for f in sf.check_package(files).findings}


def _with(path: str, text: str = "text\n") -> list[tuple[str, str]]:
    return [("SKILL.md", SKILL), (path, text)]


def _body(text: str) -> list[tuple[str, str]]:
    return [("SKILL.md", SKILL + text)]


def _front(lines: str) -> list[tuple[str, str]]:
    return [
        ("SKILL.md", f"---\nname: deploy-notes\ndescription: Use when deploying.\n{lines}---\n")
    ]


def test_a_plain_package_passes_with_nothing_to_report() -> None:
    report = sf.check_package(_with("references/steps.md"))
    assert report.ok and not report.refusals and not report.findings
    assert (report.name, report.description) == ("deploy-notes", "Use when deploying.")
    assert report.file_count == 2 and report.bytes == len(SKILL.encode()) + 5


def test_an_empty_package_is_a_report_not_an_error() -> None:
    report = sf.check_package([])
    assert not report.ok and [r.code for r in report.refusals] == ["no_skill_md"]
    assert (report.bytes, report.file_count, report.name) == (0, 0, "")


def test_the_root_skill_file_is_required_and_no_other_is_allowed() -> None:
    assert _codes([("skill.md", SKILL)]) == {"no_skill_md"}
    assert _codes([("docs/SKILL.md", SKILL)]) == {"no_skill_md", "nested_skill"}
    assert _codes(_with("docs/SKILL.md", SKILL)) == {"nested_skill"}
    assert _codes(_with("docs/SKILLS.md")) == set()


@pytest.mark.parametrize(
    "path",
    ["/etc/notes.md", "../notes.md", "a/../b.md", "a\\b.md", "a//b.md", "a/", "", "a\x07.md"],
)
def test_a_path_that_cannot_name_a_package_file_is_invalid(path: str) -> None:
    # The file also breaks a content rule and holds a finding.
    report = sf.check_package(_with(path, "\x00 <!-- a note -->\n"))
    assert {r.code for r in report.refusals} == {"path_invalid", "content_control"}
    assert {f.code for f in report.findings} == {"html_comment"}
    # The path is answered in its field; every message names the entry's place instead.
    for note in [*report.refusals, *report.findings]:
        assert note.path == path and note.message.startswith("file 2 of the request"), note
        assert not path or path not in note.message, note


def test_a_rule_about_the_package_is_not_named_by_a_file_with_an_empty_path() -> None:
    messages = {r.code: r.message for r in sf.check_package([("", "\x00")]).refusals}
    assert set(messages) == {"path_invalid", "content_control", "no_skill_md"}
    assert messages["content_control"].startswith("file 1 of the request line 1: ")
    assert messages["no_skill_md"].startswith("the package has no ")


def test_a_dotted_file_name_is_not_a_parent_segment() -> None:
    assert _codes(_with("notes..md")) == set()
    assert _codes(_with("a/b/c.md")) == set()


def test_paths_equal_after_nfc_and_case_folding_are_duplicates() -> None:
    assert _codes(_with("Notes.md") + [("notes.MD", "x")]) == {"path_duplicate"}
    composed, decomposed = "caf\u00e9.md", "cafe\u0301.md"
    assert _codes(_with(composed) + [(decomposed, "x")]) == {"path_duplicate"}
    assert _codes(_with("notes.md") + [("notes.txt", "x")]) == set()


def test_hidden_and_host_folder_paths_are_refused() -> None:
    assert _codes(_with(".env.md")) == {"path_hidden"}
    assert _codes(_with("docs/.cache/a.md")) == {"path_hidden"}
    assert _codes(_with("agents/reviewer.yaml")) == {"path_host_dir"}
    assert _codes(_with("hooks/pre.json")) == {"path_host_dir"}
    # Only at the top level, and only as a folder.
    assert _codes(_with("docs/agents/reviewer.md")) == set()
    assert _codes(_with("agents.md")) == set()


def test_only_text_extensions_and_a_license_file_are_accepted() -> None:
    for path in ("run.sh", "tool.py", "Makefile", "logo.png", "LICENSE.exe"):
        assert _codes(_with(path)) == {"file_type"}, path
    for path in (
        "LICENSE",
        "docs/LICENSE",
        "a.txt",
        "a.json",
        "a.yaml",
        "a.yml",
        "a.toml",
        "a.csv",
    ):
        assert _codes(_with(path)) == set(), path
    assert _codes(_with("a.tsv")) == set() and _codes(_with("README.MD")) == set()


def test_control_characters_are_refused_and_line_ends_are_not() -> None:
    assert _codes(_body("a\x00b")) == {"content_control"}
    assert _codes(_body("a\x1bb")) == {"content_control"}
    assert _codes(_body("a\x85b")) == {"content_control"}
    assert _codes(_body("a\rb")) == {"content_control"}
    assert _codes(_body("half \ud83d of a pair")) == {"content_control"}
    assert _codes(_body("tab\there\r\nline two\n")) == set()
    note = sf.check_package(_body("line 7\nline 8 \x00\n")).refusals[0]
    assert (note.path, note.line) == ("SKILL.md", 8)


def test_hidden_text_is_refused_in_a_file_and_in_what_the_frontmatter_yields() -> None:
    for hidden in ("\U000e0041", "\u202e", "\u2067", "a\U000e0100"):
        assert _codes(_body(f"plain {hidden} text")) == {"hidden_text"}, hex(ord(hidden[-1]))
    # A variation selector directly after a CJK ideograph selects a glyph: reported.
    after_ideograph = _body("\u845b\U000e0100")
    assert _codes(after_ideograph) == set()
    assert _findings(after_ideograph) == {"format_character"}
    # An escape in a quoted value yields the character without the file holding it.
    report = sf.check_package(_front('license: "MIT\\u202E"\n'))
    assert [(r.code, r.line) for r in report.refusals] == [("hidden_text", 4)]


# The three emoji tag sequences: a black flag, a subdivision code in tag letters, a cancel tag.
_TAG_FLAGS = [
    "\U0001f3f4" + "".join(chr(0xE0000 + ord(c)) for c in code) + "\U000e007f"
    for code in ("gbeng", "gbsct", "gbwls")
]


def test_an_emoji_flag_tag_sequence_is_reported_and_any_other_tag_is_refused() -> None:
    for flag in _TAG_FLAGS:
        for files in (_body(f"flag {flag} text"), _front(f'license: "MIT {flag}"\n')):
            assert _codes(files) == set() and _findings(files) == {"format_character"}, ascii(flag)
        assert sf.label_fault(flag) == "", ascii(flag)
    scotland = _TAG_FLAGS[1]
    for hidden in (
        "\U000e0041",
        "\U0001f3f4\U000e0061\U000e0062\U000e0063\U000e007f",  # the tags of no flag
        "\U0001f3f4\U000e0075\U000e0073\U000e0074\U000e0078\U000e007f",  # a flag not of the three
        scotland[:-1],  # no cancel tag
        scotland[1:],  # no black flag
        scotland + "\U000e0041",  # a tag after the cancel tag
    ):
        assert _codes(_body(f"plain {hidden} text")) == {"hidden_text"}, ascii(hidden)
        assert sf.label_fault(hidden) == "hidden_text", ascii(hidden)


def test_a_control_character_that_a_yaml_escape_yields_is_refused() -> None:
    # The file's text holds the escape; the loaded value holds the character.
    for escape in ("\\e[2J", "\\0", "\\a", "\\x9b", "\\uD83D"):
        report = sf.check_package(_front(f'license: "MIT{escape}"\n'))
        assert [(r.code, r.line) for r in report.refusals] == [("content_control", 4)], escape
    described = '---\nname: deploy-notes\ndescription: "Use when deploying.\\e[2J"\n---\n'
    report = sf.check_package([("SKILL.md", described)])
    assert [(r.code, r.line) for r in report.refusals] == [("content_control", 3)]
    # A tab and a line feed are text in a value as they are in a file, and a file with
    # carriage return and line feed line ends yields no carriage return.
    assert _codes(_front('license: "MIT\\tor\\nApache-2.0"\n')) == set()
    windows = sf.check_package([("SKILL.md", SKILL.replace("\n", "\r\n"))])
    assert windows.ok and windows.description == "Use when deploying."


def test_an_implicit_directional_mark_is_a_finding() -> None:
    for mark in ("\u200e", "\u200f", "\u061c", "\u00ad", "\u200b", "\ufe0f"):
        files = _body(f"text {mark} text")
        assert _codes(files) == set() and _findings(files) == {"format_character"}, hex(ord(mark))


def test_every_format_character_is_refused_or_reported() -> None:
    """A Cf character neither pattern names would pass unseen."""
    missed = [
        hex(cp)
        for cp in range(sys.maxunicode + 1)
        if unicodedata.category(chr(cp)) == "Cf"
        and not sf._HIDDEN.match(chr(cp))
        and not sf._FORMAT.match(chr(cp))
    ]
    assert not missed


def test_a_shell_form_is_refused_and_an_exclamation_in_prose_is_not() -> None:
    assert _codes(_body("!`date`\n")) == {"shell_form"}
    assert _codes(_body("Now: !`git status`\n")) == {"shell_form"}
    assert _codes(_body("```!\ndate\n```\n")) == {"shell_form"}
    # `!` inside a word, and a fence with a language tag.
    assert _codes(_body("Done!`ok` and wow!\n")) == set()
    assert _codes(_body("```bash\necho hi\n```\n")) == set()
    assert _codes(_with("references/run.md", "x\n\n  !`rm -rf .`\n")) == {"shell_form"}


def test_a_credential_is_refused_at_its_line_and_a_placeholder_is_not() -> None:
    secret = "AKIA" + "IOSFODNN7EXAMPLE"[::-1]
    report = sf.check_package(_body(f"first\naws_access_key_id = {secret}\n"))
    assert [(r.code, r.line) for r in report.refusals] == [("secret", 8)]
    assert secret not in report.refusals[0].message
    # A key word joined to a prefix by `_`, five characters before the value's first
    # space, and a variable.
    assert _codes(_body("Set `LOOM_API_KEY=<your-token>` before the call.\n")) == set()
    assert _codes(_body("Set `api_key=<your token>` before the call.\n")) == set()
    assert _codes(_body('export LOOM_API_KEY="<token>"\n')) == set()
    assert _codes(_body("curl -H 'Authorization: Bearer $LOOM_API_KEY'\n")) == set()
    # Neither angle brackets nor a space is what passes: eight characters after a key
    # word, before the first space, are refused.
    assert _codes(_body("Set `api_key=<your-api-key>` before the call.\n")) == {"secret"}
    assert _codes(_body("Set `api_key=<your-api-key here>` before the call.\n")) == {"secret"}


def test_the_size_limits_are_refusals_with_a_code() -> None:
    assert _codes(_with("big.md", "x" * sf.FILE_BYTES_MAX)) == set()
    assert _codes(_with("big.md", "x" * (sf.FILE_BYTES_MAX + 1))) == {"file_too_large"}
    # Bytes, not characters.
    assert _codes(_with("big.md", "\u00e9" * (sf.FILE_BYTES_MAX // 2 + 1))) == {"file_too_large"}
    five = [(f"part{i}.md", "x" * 90_000) for i in range(5)]
    assert _codes([("SKILL.md", SKILL), *five]) == {"skill_too_large"}
    many = [(f"n{i}.md", "x") for i in range(sf.FILES_MAX)]
    assert _codes([("SKILL.md", SKILL), *many]) == {"too_many_files"}
    assert _codes([("SKILL.md", SKILL), *many[:-1]]) == set()


def test_text_past_a_size_limit_is_not_read() -> None:
    shell = "!`date`\n<!-- a note -->\n`memory.set`\n"
    # A file over the file limit: no content rule reads it, and the other files are read.
    big = shell + "x" * sf.FILE_BYTES_MAX
    report = sf.check_package([("SKILL.md", SKILL + shell), ("big.md", big)])
    assert [(r.code, r.path) for r in report.refusals] == [
        ("file_too_large", "big.md"),
        ("shell_form", "SKILL.md"),
    ]
    assert [(f.code, f.path) for f in report.findings] == [("html_comment", "SKILL.md")]
    assert len(report.content_sha256) == 64
    # A package over a package limit: no content rule reads any file, and no hash and no
    # operation is answered. The path and frontmatter rules still answer.
    five = [(f"part{i}.md", shell + "x" * 90_000) for i in range(5)]
    many = [(f"n{i}.md", shell) for i in range(sf.FILES_MAX)]
    for extra, code in ((five, "skill_too_large"), (many, "too_many_files")):
        files = [("SKILL.md", SKILL + shell), *extra]
        report = sf.check_package(files)
        assert [r.code for r in report.refusals] == [code] and not report.findings
        assert (report.name, report.content_sha256) == ("deploy-notes", "")
        assert report.file_count == len(files)
        assert report.bytes == sum(len(text.encode()) for _, text in files)
        assert sf.package_mentions(files, {"memory"}) == []
        assert [m.name for m in sf.package_mentions(files[:2], {"memory"})] == ["memory.set"]
    unnamed = [("SKILL.md", "---\nname: Deploy Notes\n---\n"), ("run.sh", "x"), *five]
    assert _codes(unnamed) == {
        "skill_too_large",
        "file_type",
        "name_invalid",
        "frontmatter_value",
    }


def test_findings_are_reported_and_refuse_nothing() -> None:
    cases = {
        "html_comment": "<!-- a note -->\n",
        "encoded_run": "A" * 200 + "\n",
        "external_link": "See https://example.com/page\n",
        "path_reference": "Read @docs/steps.md first\n",
    }
    for code, text in cases.items():
        report = sf.check_package(_body(text))
        assert report.ok and {f.code for f in report.findings} == {code}, code
        assert report.findings[0].line == 7
    for text in ("A" * 199 + "\n", "mail a@b.co\n", "ask @reviewer.\n", "a < b -- c\n"):
        assert _findings(_body(text)) == set(), text


def test_a_byte_order_mark_before_the_frontmatter_is_a_finding() -> None:
    report = sf.check_package([("SKILL.md", "\ufeff" + SKILL)])
    assert report.ok and report.name == "deploy-notes"
    assert [f.code for f in report.findings] == ["bom_before_frontmatter"]


def test_a_rule_broken_on_many_lines_is_answered_once_at_the_first() -> None:
    report = sf.check_package(_body("!`a`\n!`b`\n!`c`\n"))
    assert [(r.code, r.line) for r in report.refusals] == [("shell_form", 7)]


def test_every_refusal_of_the_folder_is_answered_in_one_call() -> None:
    files = [
        ("SKILL.md", SKILL + "!`date`\n"),
        ("run.sh", "x"),
        (".env", "x"),
        ("agents/a.md", "\x00"),
    ]
    assert _codes(files) == {
        "shell_form",
        "file_type",
        "path_hidden",
        "path_host_dir",
        "content_control",
    }


def test_no_message_repeats_a_value_of_the_package() -> None:
    canary = "zebra-canary-value"
    files = [
        (
            "SKILL.md",
            f"---\nname: {canary.upper()}\ndescription: [{canary}]\nlicense: {{a: {canary}}}\n"
            f"metadata:\n  owner: [{canary}]\nmodel: {canary}\n---\n!`{canary}`\n"
            f"<!-- {canary} -->\n",
        ),
        (f"{canary}.sh", canary),
    ]
    report = sf.check_package(files)
    assert not report.ok and len(report.refusals) >= 6
    for note in [*report.refusals, *report.findings]:
        message = note.message.replace(note.path, "") if note.path else note.message
        assert canary not in message.lower(), note


def test_the_served_skills_generator_imports_the_two_byte_limits() -> None:
    # The served-skills generator holds the same two numbers by importing them.
    from scripts.codegen import served_skills

    assert served_skills.FILE_BYTES_MAX is sf.FILE_BYTES_MAX
    assert served_skills.SKILL_BYTES_MAX is sf.SKILL_BYTES_MAX
