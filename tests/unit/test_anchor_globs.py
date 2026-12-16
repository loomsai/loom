"""Anchor globs: syntax refusals, classes and the buckets a covering glob is stored at."""

from __future__ import annotations

import pytest

from server.code.domain.anchor_globs import (
    GLOB_CHARS_MAX,
    GlobSyntax,
    buckets,
    compile_glob,
    lookup_keys,
    matches,
    stored_name,
)


@pytest.mark.parametrize(
    ("glob", "prefix", "cls", "key"),
    [
        ("**", "", "all", ""),
        ("**/*", "", "all", ""),
        ("src/**", "src/", "subtree", ""),
        ("docs/", "docs/", "subtree", ""),
        ("**/*.ts", "", "ext", ".ts"),
        ("*.py", "", "ext", ".py"),
        ("*.tar.gz", "", "ext", ".tar.gz"),
        ("src/**/*.test.ts", "src/", "ext", ".test.ts"),
        ("**/Makefile", "", "basename", "Makefile"),
        ("src/**/Makefile", "src/", "basename", "Makefile"),
        # one level below the prefix only, so the RE2 decides
        ("src/*.ts", "src/", "regex", ""),
        ("src/{a,b}/*.ts", "src/", "regex", ""),
        ("src/[ab].py", "src/", "regex", ""),
        ("/src/a*/b.py", "src/", "regex", ""),
    ],
)
def test_a_glob_is_stored_at_its_prefix_under_its_class(glob, prefix, cls, key):
    compiled = compile_glob(glob)
    assert (compiled.prefix, compiled.cls, compiled.key) == (prefix, cls, key)
    assert stored_name(compiled) == f"#{cls}:{key}"


def test_a_trailing_slash_reads_as_everything_below():
    assert compile_glob("docs/").text == "docs/**"
    assert compile_glob("/docs/").text == "docs/**"


def test_a_nearer_glob_ranks_higher():
    assert compile_glob("src/billing/**").rank > compile_glob("src/**").rank
    assert compile_glob("src/**").rank > compile_glob("src/**/*.py").rank
    assert compile_glob("**/*.py").rank < 0


@pytest.mark.parametrize(
    ("glob", "reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("/", "empty"),
        ("!src/**", "negation"),
        ("src\\a.py", "backslash"),
        ("src/\x01.py", "control_char"),
        ("src/../secrets/**", "parent_path"),
        ("src/{a,b", "unbalanced_braces"),
        ("src/[z-a].py", "bad_class"),
    ],
)
def test_a_glob_loom_does_not_read_names_its_reason(glob, reason):
    with pytest.raises(GlobSyntax) as raised:
        compile_glob(glob)
    assert raised.value.reason == reason


def test_a_glob_is_bounded_at_200_characters():
    longest = "src/" + "a" * (GLOB_CHARS_MAX - len("src/") - len("/**")) + "/**"
    assert len(longest) == GLOB_CHARS_MAX == 200
    assert compile_glob(longest).cls == "subtree"
    with pytest.raises(GlobSyntax) as raised:
        compile_glob("a" + longest)
    assert raised.value.reason == "glob_too_long"


def test_a_directory_glob_is_bounded_as_it_is_stored():
    """A trailing `/` reads as `/**`: the bound holds for that form, and a leading `/`
    the stored form drops does not count."""
    directory = "a" * (GLOB_CHARS_MAX - len("/**")) + "/"
    assert compile_glob(directory).text == directory + "**"
    assert compile_glob("/" + directory).cls == "subtree"
    with pytest.raises(GlobSyntax) as raised:
        compile_glob("a" + directory)
    assert raised.value.reason == "glob_too_long"


def test_lookup_keys_list_every_directory_then_the_path():
    assert lookup_keys("src/billing/invoice.py") == [
        "",
        "src/",
        "src/billing/",
        "src/billing/invoice.py",
    ]
    assert lookup_keys("Makefile") == ["", "Makefile"]


def test_buckets_hold_every_dot_suffix_of_the_base_name():
    points = buckets("src/a.test.ts")
    assert ("src/", "#ext:.ts") in points
    assert ("src/", "#ext:.test.ts") in points
    assert ("", "#ext:.test.ts") in points
    assert ("src/", "#basename:a.test.ts") in points
    assert points[-1] == ("", "#all:")
    assert points.count(("", "#all:")) == 1


def test_a_root_file_looks_only_at_the_root():
    """Fails when a file at the repository root looks under a directory, or a base name
    with no dot is given an extension bucket."""
    assert buckets("Makefile") == [
        ("", "#subtree:"),
        ("", "#basename:Makefile"),
        ("", "#regex:"),
        ("", "#all:"),
    ]


GLOBS = [
    "**",
    "**/*",
    "src/**",
    "src/**/*",
    "docs/",
    "**/*.ts",
    "**/*.test.ts",
    "src/**/*.test.ts",
    "*.py",
    "*.md",
    "*.tar.gz",
    "**/Makefile",
    "src/**/Makefile",
    "Make*",
    "src/*.ts",
    "src/{a,b}/*.ts",
    "src/[ab].py",
    "src/a*/b.py",
    "src/billing/**",
    "**/billing/*.py",
    "**/x/**",
]
PATHS = [
    "Makefile",
    "Makefile.am",
    "README.md",
    "a.py",
    "x.tar.gz",
    "a/x/b.c",
    "docs/x.md",
    "lib/billing/x.py",
    "src/Makefile",
    "src/a.py",
    "src/a.test.ts",
    "src/a.ts",
    "src/a1/b.py",
    "src/b.py",
    "src/b/z.ts",
    "src/billing/invoice.py",
    "src/x/Makefile",
    "src/x/y.test.ts",
]


@pytest.mark.parametrize("glob", GLOBS)
def test_buckets_find_every_glob_that_matches(glob):
    """A glob that matches a path sits at one of the path's buckets, and outside the
    `#regex:` class every glob at one of them matches: only regex rows need RE2."""
    compiled = compile_glob(glob)
    point = (compiled.prefix, stored_name(compiled))
    for path in PATHS:
        found = point in buckets(path)
        if matches(compiled, path):
            assert found, path
        elif compiled.cls != "regex":
            assert not found, path
