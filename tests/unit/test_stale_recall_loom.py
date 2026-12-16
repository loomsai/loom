"""The exposure adapter withholds a lesson only when every code link is missing."""

from __future__ import annotations

from bench.stale_recall_loom import (
    memory_namespace,
    note_key,
    recall_text,
    repo_tag,
    served,
    worst_state,
)


def test_repo_tag_matches_the_plugin_identity() -> None:
    assert repo_tag("https://github.com/sphinx-doc/sphinx.git") == "repo:5a4f9956c9"
    assert repo_tag("git@github.com:sphinx-doc/sphinx.git") == "repo:5a4f9956c9"
    assert repo_tag("/tmp/sphinx.git") == ""


def test_namespace_and_key_ignore_the_bench_label() -> None:
    assert memory_namespace("/tmp/stale-recall-state/sphinx-doc__sphinx-7590") == (
        "notes-sphinx-doc-sphinx-7590"
    )
    assert note_key("sphinx/__init__.py", "def build_main(argv):") == note_key(
        "sphinx/__init__.py", "def build_main(argv):"
    )
    assert note_key("sphinx/__init__.py", "def build_main(argv):") != note_key(
        "sphinx/__init__.py", "def build_main(argv=None):"
    )


def test_retire_removed_drops_only_an_all_missing_lesson() -> None:
    assert served([])
    assert served([{"state": "fresh"}])
    assert served([{"state": "changed"}])
    assert served([{"state": "moved"}])
    assert served([{"state": "unresolved"}])
    assert served([{"state": "missing"}, {"state": "unresolved"}])
    assert not served([{"state": "missing"}])
    assert not served([{"state": "missing"}, {"state": "missing"}])


def test_recall_quotes_served_excerpts_and_skips_missing_ones() -> None:
    text = recall_text(
        [
            {
                "key": "code/note/a",
                "path": "sphinx/a.py",
                "value": "def still_here():",
                "links": [{"state": "fresh"}],
            },
            {
                "key": "code/note/b",
                "path": "sphinx/b.py",
                "value": "def edited_line():",
                "links": [{"state": "changed"}],
            },
            {
                "key": "code/note/c",
                "path": "sphinx/c.py",
                "value": "def gone_line():",
                "links": [{"state": "missing"}],
            },
        ]
    )
    assert "def still_here():" in text
    assert "def edited_line():" in text
    assert "(code changed)" in text
    assert "def gone_line():" not in text
    assert "(code fresh)" not in text
    assert worst_state([{"state": "fresh"}, {"state": "missing"}]) == "missing"
