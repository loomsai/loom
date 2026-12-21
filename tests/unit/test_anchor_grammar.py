"""`anchor_grammar`: anchor forms, the repository scope, bounds and the text warnings of
a parse. CH-free."""

from __future__ import annotations

import hashlib
import time

import pytest

from server.knowledge.domain.anchor_grammar import (
    ENTRY_CHARS_MAX,
    EXPLICIT_ANCHORS_MAX,
    PREFIXLESS_GLOBS_MAX,
    SCOPE_REPOS_MAX,
    AnchorRules,
    AnchorWarning,
    Declared,
    ParsedDocument,
    RepoScope,
    anchor_key,
    code_names,
    parse_document,
    parse_entry,
    repo_ref_shape,
    repository_scope,
    row_inputs,
)
from server.knowledge.domain.frontmatter import read_frontmatter
from server.knowledge.domain.section_split import blank_markers
from server.knowledge.domain.sections import DOCUMENT_KEY
from server.memory.domain import pr_block

REPO_A = "0123456789"
REPO_B = "abcdef0123"


def _parse(
    text: str,
    *,
    tags: tuple[str, ...] = (),
    trunk_repo: str = REPO_A,
    frontmatter_repo_id: str = "",
    document_repo: str = "",
    placed: bool = False,
) -> ParsedDocument:
    return parse_document(
        text=text,
        frontmatter=read_frontmatter(text),
        source_uri="doc://guide.md",
        tags=tags,
        trunk_repo=trunk_repo,
        frontmatter_repo_id=frontmatter_repo_id,
        repo_path="",
        rules=AnchorRules(document_repo=document_repo),
        document_flag_off=False,
        previous_sections=[],
        placed=placed,
    )


@pytest.mark.parametrize(
    ("entry", "kind", "declared", "path", "name"),
    [
        ("#charge", "symbol", "#charge", "", "charge"),
        (
            "src/billing.py#Invoice.total",
            "symbol",
            "src/billing.py#Invoice.total",
            "src/billing.py",
            "Invoice.total",
        ),
        (
            "src/billing.py#charge()",
            "symbol",
            "src/billing.py#charge()",
            "src/billing.py",
            "charge",
        ),
        ("src/billing.py", "file", "src/billing.py", "src/billing.py", ""),
        ("./src/billing.py", "file", "src/billing.py", "src/billing.py", ""),
        ("/src/billing.py", "file", "src/billing.py", "src/billing.py", ""),
        ("'src/billing.py'", "file", "src/billing.py", "src/billing.py", ""),
        ("`src/billing.py`", "file", "src/billing.py", "src/billing.py", ""),
        ("src/**", "glob", "src/**", "src/**", ""),
        ("docs/", "glob", "docs/", "docs/**", ""),
        ("**/*.tar.gz", "glob", "**/*.tar.gz", "**/*.tar.gz", ""),
    ],
)
def test_an_entry_reads_as_its_form(
    entry: str, kind: str, declared: str, path: str, name: str
) -> None:
    parsed = parse_entry(entry)
    assert isinstance(parsed, Declared)
    assert (parsed.kind, parsed.declared, parsed.path, parsed.name) == (kind, declared, path, name)
    assert (parsed.glob is not None) == (kind == "glob")


@pytest.mark.parametrize(
    ("entry", "detail"),
    [
        ("", "empty"),
        ("./", "empty"),
        ('""', "empty"),
        ("!src/**", "negation"),
        ("src\\a.py", "backslash"),
        ("src/../a.py", "parent_path"),
        ("src/a.py#not a name", "bad_name"),
        ("src/a.py#", "bad_name"),
        ("src/*.py#charge", "glob_symbol"),
        ("src/{a,b", "unbalanced_braces"),
        ("src/[z-a].py", "bad_class"),
        ("a" * (ENTRY_CHARS_MAX + 1), "too_long"),
    ],
)
def test_an_entry_loom_cannot_read_draws_bad_syntax(entry: str, detail: str) -> None:
    parsed = parse_entry(entry)
    assert isinstance(parsed, AnchorWarning)
    assert (parsed.code, parsed.detail) == ("bad_syntax", detail)
    assert len(parsed.declared) <= ENTRY_CHARS_MAX


def test_anchor_key_names_the_section_channel_and_text() -> None:
    key = anchor_key("s1", "inline", "src/a.py")
    assert key == anchor_key("s1", "inline", "src/a.py")
    assert len(key) == 24 and key.startswith("a")
    assert key != anchor_key("s2", "inline", "src/a.py")
    assert key != anchor_key("s1", "frontmatter", "src/a.py")
    assert key != anchor_key("s1", "inline", "src/b.py")


def test_scope_order_is_trunk_then_tags_then_loom_repo() -> None:
    tags = [f"repo:{REPO_B}", f"repo:{REPO_A}", "repo:short", "team:billing"]
    both = {"frontmatter_repo": "acme/billing", "frontmatter_repo_id": "fedcba9876"}
    assert repository_scope(trunk_repo="1111111111", tags=tags, **both) == RepoScope(
        ("1111111111",), "trunk"
    )
    assert repository_scope(trunk_repo="", tags=tags, **both) == RepoScope((REPO_A, REPO_B), "tag")
    assert repository_scope(trunk_repo="", tags=[], **both) == RepoScope(
        ("fedcba9876",), "frontmatter", ref="acme/billing"
    )
    assert repository_scope(
        trunk_repo="", tags=[], frontmatter_repo="", frontmatter_repo_id=""
    ) == (RepoScope((), "none"))


def test_a_well_formed_loom_repo_value_keeps_the_frontmatter_level_unresolved() -> None:
    """A name the registry lacks and a repository the writer cannot read answer alike."""
    scope = repository_scope(
        trunk_repo="", tags=[], frontmatter_repo="acme/unknown", frontmatter_repo_id=""
    )
    assert scope == RepoScope((), "frontmatter", ref="acme/unknown")
    garbled = repository_scope(
        trunk_repo="", tags=[], frontmatter_repo="!!! ???", frontmatter_repo_id=""
    )
    assert garbled == RepoScope((), "none")


@pytest.mark.parametrize(
    ("value", "shaped"),
    [
        ("acme/billing", True),
        ("github.com/acme/billing", True),
        ("git@github.com:acme/billing.git", True),
        ("https://github.com/acme/billing", True),
        ("repo:0123456789", True),
        ("billing-code", True),
        # a registry name can hold an `@`; a `?` or a `#` is no part of a reference
        ("git.example/acme/api@v2", True),
        # and so can it hold the three escaped: the reference names no id by itself
        ("git.example/acme/api%40team", True),
        ("https://git.example/acme/api%3Fmade-up", True),
        # a `%` is a character of a reference; a `=` beside an escape is none
        ("acme/api%20team", True),
        ("git.example/acme/api%3Fname=made-up", False),
        ("git.example/acme/api?name=made-up", False),
        ("https://git.example/acme/api#made-up", False),
        ("two words", False),
        ("---", False),
        ("", False),
    ],
)
def test_repo_ref_shape(value: str, shaped: bool) -> None:
    assert repo_ref_shape(value) is shaped


def test_row_inputs_hash_the_sorted_repo_tags_and_the_document_switch() -> None:
    assert row_inputs([f"repo:{REPO_B}", f"repo:{REPO_A}", "x"], 0, "") == row_inputs(
        [f"repo:{REPO_A}", f"repo:{REPO_B}"], 0, ""
    )
    assert row_inputs([], 0, "") != row_inputs([f"repo:{REPO_A}"], 0, "")
    assert row_inputs([f"repo:{REPO_A}"], 0, "") != row_inputs([f"repo:{REPO_A}"], 1, "")


def test_row_inputs_hash_the_hidden_spans_only_when_there_are_some() -> None:
    # No span digests as an older build digests the row, so the two agree mid-upgrade.
    seed = "\n".join([f"repo:{REPO_A}", "auto_anchors_off=0"])
    before = hashlib.sha256(seed.encode()).hexdigest()
    assert row_inputs([f"repo:{REPO_A}"], 0, "") == before
    assert row_inputs([f"repo:{REPO_A}"], 0, "[]") == before
    spans = '[{"end":9,"passage_sha256":"ab","place":"","reason":"display_none","start":0}]'
    assert row_inputs([f"repo:{REPO_A}"], 0, spans) != before


def test_frontmatter_and_inline_declarations_land_in_their_sections() -> None:
    text = (
        "---\npaths: [src/a.py, '#charge']\nglobs: src/**\n---\n"
        "# Guide\n\nIntro.\n\n"
        '## Billing\n\n<!-- loom:covers src/billing.py#Invoice "docs/a b.md" -->\n\n'
        "```\n<!-- loom:covers src/fenced.py -->\n```\n"
    )
    parsed = _parse(text)
    billing = next(s for s in parsed.sections if s.path[-1:] == ("Billing",))
    found = [(d.section_key, d.channel, d.kind, d.declared, d.declared_in) for d in parsed.explicit]
    assert found == [
        (DOCUMENT_KEY, "frontmatter", "file", "src/a.py", "paths"),
        (DOCUMENT_KEY, "frontmatter", "symbol", "#charge", "paths"),
        (DOCUMENT_KEY, "frontmatter", "glob", "src/**", "globs"),
        (billing.key, "inline", "symbol", "src/billing.py#Invoice", ""),
        (billing.key, "inline", "file", "docs/a b.md", ""),
    ]
    assert parsed.scope == RepoScope((REPO_A,), "trunk")
    assert parsed.warnings == []


def test_the_same_declaration_twice_is_one_anchor() -> None:
    text = "---\npaths: [src/a.py]\ncovers: src/a.py\n---\n# T\n"
    parsed = _parse(text)
    assert [(d.declared, d.declared_in) for d in parsed.explicit] == [("src/a.py", "paths")]


def test_text_warnings_name_the_entry_channel_and_section() -> None:
    text = (
        "---\npaths: [src/../x.py]\nloom-check: maybe\n---\n"
        "# Guide\n\n## Billing\n\n<!-- loom:watch src/a.py -->\n<!-- loom:covers !src/** -->\n"
    )
    parsed = _parse(text)
    assert parsed.explicit == []
    assert parsed.warnings == [
        AnchorWarning("bad_syntax", "loom-check", "frontmatter", "", "not_a_boolean"),
        AnchorWarning("bad_syntax", "src/../x.py", "frontmatter", "", "parent_path"),
        AnchorWarning(
            "bad_syntax", "<!-- loom:watch src/a.py -->", "inline", "Billing", "unknown_marker"
        ),
        AnchorWarning("bad_syntax", "!src/**", "inline", "Billing", "negation"),
    ]


def test_the_markers_loom_writes_into_an_instruction_file_draw_no_warning() -> None:
    """The setup block's ends, the learned section's start and a memory marker on a line
    of its own are blanked like any marker, and a file holding them is answered no
    warning; a marker Loom does not write still is, also one that starts like theirs."""
    text = (
        "# Agents\n\n<!-- loom:start (managed by Loom setup: edits here are overwritten) -->\n"
        "## Loom\n\nUse Loom.\n\n<!-- loom:end -->\n\n"
        "<!-- loom:learned -->\n## Rules learned in Loom sessions\n\n"
        "- Run the linter first. <!-- loom:3f2a9c1e7b4d.9e1c22ab -->\n"
        "<!-- loom:0a1b2c3d4e5f.12345678 -->\n"
    )
    parsed = _parse(text)
    assert (parsed.explicit, parsed.warnings) == ([], [])
    assert blank_markers(text).count("loom:") == 1  # the marker that ends a rule is text
    typos = ["<!-- loom:learn -->", "<!-- loom:starts here -->", "<!-- loom:startx -->"]
    typo = _parse(text + "".join(f"{t}\n" for t in typos))
    assert [(w.declared, w.detail) for w in typo.warnings] == [(t, "unknown_marker") for t in typos]


def test_decision_block_markers_are_not_unknown_markers() -> None:
    """A document that holds a PR's Loom decisions block draws no warning for its markers,
    and a marker that only starts like theirs still does."""
    entry = pr_block.BlockEntry(
        key="decision:00000000000000aa",
        stage="decided",
        outcome="Keep src/a.py small.",
        scenario="Module size.",
        reasoning="",
        alternatives=(),
    )
    block = pr_block.render([entry], (), more=0, private=0, run_ids=["cc-1"]).text
    text = f"# Guide\n\n## Change\n\n{block}\n\n{pr_block.render_empty(['cc-1']).text}\n"
    assert _parse(text).warnings == []
    typo = _parse(text + "<!-- loom:decisions -->\n")
    assert [(w.declared, w.detail) for w in typo.warnings] == [
        ("<!-- loom:decisions -->", "unknown_marker")
    ]


def test_a_covers_marker_with_no_entry_is_empty() -> None:
    parsed = _parse("# Guide\n<!-- loom:covers -->\n<!-- loom:covers  -->\n")
    assert parsed.explicit == []
    assert [(w.code, w.declared, w.section, w.detail) for w in parsed.warnings] == [
        ("bad_syntax", "<!-- loom:covers -->", "Guide", "empty"),
        ("bad_syntax", "<!-- loom:covers  -->", "Guide", "empty"),
    ]


@pytest.mark.parametrize(
    "line",
    [
        "<!-- loom:covers a" + " " * 200_000 + "b -->",
        "<!-- loom:covers a" + " " * 200_000 + "-->",
        "<!-- loom:covers a" + " --> " * 50_000 + "-->",
    ],
)
def test_a_marker_with_long_blank_runs_parses_in_one_pass(line: str) -> None:
    """A pattern that backtracks across blank runs takes minutes on these lines."""
    started = time.perf_counter()
    parsed = _parse(f"# Guide\n{line}\n")
    assert time.perf_counter() - started < 2
    assert [d.declared for d in parsed.explicit][:1] == ["a"]


def test_a_frontmatter_that_does_not_load_is_one_warning() -> None:
    parsed = _parse("---\npaths: [a\n---\n# T\n")
    assert [(w.code, w.channel, w.detail.split(":")[0]) for w in parsed.warnings] == [
        ("bad_syntax", "frontmatter", "frontmatter")
    ]


def test_anchors_without_a_repository_scope_warn_once() -> None:
    parsed = _parse("---\npaths: [src/a.py, src/b.py]\n---\n# T\n", trunk_repo="")
    assert parsed.scope == RepoScope((), "none")
    assert len(parsed.explicit) == 2
    assert parsed.warnings == [AnchorWarning("no_repository_scope")]
    assert _parse("# T\n", trunk_repo="").warnings == []


def test_a_repository_document_in_a_collection_scopes_nothing_and_warns_of_nothing() -> None:
    """Fails when a repository's own document written into a collection takes its
    repository from its `repo:` tag, or warns that its anchors have no scope: the
    code-linked features stay with the repository's code namespace."""
    text = "---\npaths: [src/a.py]\n---\n# T\n\nCall `charge` here.\n"
    parsed = _parse(text, tags=(f"repo:{REPO_A}",), trunk_repo="", placed=True)
    assert parsed.scope == RepoScope((), "placed")
    assert parsed.warnings == [] and not parsed.auto.allowed and parsed.automatic == []
    assert repository_scope(
        trunk_repo=REPO_A, tags=[], frontmatter_repo="", frontmatter_repo_id="", placed=True
    ) == RepoScope((), "placed")


def test_a_loom_repo_value_that_names_nothing_draws_no_text_warning() -> None:
    parsed = _parse("---\nloom-repo: acme/unknown\npaths: [src/a.py]\n---\n# T\n", trunk_repo="")
    assert parsed.scope == RepoScope((), "frontmatter", ref="acme/unknown")
    assert parsed.warnings == []


@pytest.mark.parametrize(
    "ref",
    [
        "git.example/acme/api%40team",
        "https://git.example/acme/api%3Fmade-up",
        "git.example/acme/api%23team",
    ],
)
def test_a_loom_repo_value_with_an_escape_does_not_take_the_namespace_default(ref: str) -> None:
    """Fails when a `loom-repo:` reference that names no id, because a part of it holds
    a percent-encoded `@`, `?` or `#`, is judged as no reference: the document would take
    its namespace's default repository, where a reference keeps the frontmatter level
    for the registry to resolve by name, as one with an `@` in a part does."""
    scope = repository_scope(
        trunk_repo="",
        tags=[],
        frontmatter_repo=ref,
        frontmatter_repo_id="",
        document_repo=REPO_A,
        document_repo_ref="acme/billing",
    )
    assert scope == RepoScope((), "frontmatter", ref=ref)
    text = f"---\nloom-repo: '{ref}'\npaths: [src/a.py]\n---\n# T\n"
    parsed = _parse(text, trunk_repo="", document_repo=REPO_A)
    assert parsed.scope == scope
    assert parsed.warnings == []


def test_a_loom_repo_value_that_is_no_reference_draws_bad_syntax() -> None:
    parsed = _parse("---\nloom-repo: two words\n---\n# T\n", trunk_repo="")
    assert parsed.scope == RepoScope((), "none")
    assert parsed.warnings == [
        AnchorWarning("bad_syntax", "two words", "frontmatter", "", "loom-repo")
    ]


def test_explicit_anchors_are_bounded() -> None:
    entries = "\n".join(f"  - src/f{i}.py" for i in range(EXPLICIT_ANCHORS_MAX + 1))
    parsed = _parse(f"---\npaths:\n{entries}\n---\n# T\n")
    assert len(parsed.explicit) == EXPLICIT_ANCHORS_MAX
    assert parsed.explicit[-1].declared == f"src/f{EXPLICIT_ANCHORS_MAX - 1}.py"
    assert parsed.warnings == [
        AnchorWarning("limit_exceeded", detail=f"explicit_anchors:{EXPLICIT_ANCHORS_MAX}")
    ]


def test_prefixless_globs_are_bounded_and_prefixed_ones_are_not() -> None:
    prefixless = [f"**/*.e{i}" for i in range(PREFIXLESS_GLOBS_MAX + 2)]
    prefixed = [f"src/d{i}/**" for i in range(PREFIXLESS_GLOBS_MAX + 2)]
    listed = "".join(f"  - '{g}'\n" for g in prefixless + prefixed)
    parsed = _parse(f"---\nglobs:\n{listed}---\n# T\n")
    kept = [d.declared for d in parsed.explicit]
    assert kept == prefixless[:PREFIXLESS_GLOBS_MAX] + prefixed
    assert parsed.warnings == [
        AnchorWarning("limit_exceeded", detail=f"prefixless_globs:{PREFIXLESS_GLOBS_MAX}")
    ]


def test_the_scope_is_bounded() -> None:
    ids = [f"{i:010x}" for i in range(SCOPE_REPOS_MAX + 1)]
    parsed = _parse("# T\n", tags=tuple(f"repo:{r}" for r in ids), trunk_repo="")
    assert parsed.scope == RepoScope(tuple(ids[:SCOPE_REPOS_MAX]), "tag")
    assert parsed.warnings == [
        AnchorWarning("limit_exceeded", detail=f"repositories:{SCOPE_REPOS_MAX}")
    ]


def test_each_section_records_the_names_it_writes_as_code() -> None:
    """A symbol at the document level may be a container, which follows the names of
    every section."""
    body = "# Guide\n\nCall `charge_card()` and `Invoice.total`.\n\n## Other\n\nSee `refund`.\n"
    parsed = _parse(f"---\npaths: ['#Invoice']\n---\n{body}")
    by_title = {s.path[-1]: s.key for s in parsed.sections if s.path}
    assert parsed.cited == {
        by_title["Guide"]: ("charge_card", "total"),
        by_title["Other"]: ("refund",),
    }


def test_only_sections_that_declare_a_file_or_a_symbol_are_tokenized() -> None:
    """With automatic anchors off (here: no repository scope), a write without such an
    anchor reads no cited name, so tokenizes nothing; with them on, any section's names
    may be read."""
    body = (
        "# Free\n\nSee `refund`.\n"
        "# Filed\n<!-- loom:covers src/billing.py -->\nSee `charge`.\n"
        "# Named\n<!-- loom:covers #Invoice -->\nSee `total`.\n"
        "# Globbed\n<!-- loom:covers src/** -->\nSee `tax`.\n"
    )
    assert _parse(body.split("# Filed")[0], trunk_repo="").cited == {}
    parsed = _parse(f"---\npaths: ['src/billing.py']\n---\n{body}", trunk_repo="")
    by_title = {s.path[-1]: s.key for s in parsed.sections if s.path}
    assert parsed.cited == {by_title["Filed"]: ("charge",), by_title["Named"]: ("total",)}
    assert ("refund",) in _parse(body).cited.values()
    marked = "`charge_card` and `charge_card`\n<!-- loom:covers `refund_all` -->\n"
    assert code_names(marked) == ["charge_card"]


def _rules(**repo: object) -> object:
    from server.code.domain.index import repo_documents
    from server.knowledge.domain.anchor_grammar import RepoAnchorOptions

    options = repo_documents.Options(**repo)  # type: ignore[arg-type]
    return AnchorRules(repos={REPO_A: RepoAnchorOptions.of(options)})


@pytest.mark.parametrize(
    ("level", "expected"),
    [
        ("none", (True, "")),
        ("repository", (False, "repository")),
        ("excluded_path", (False, "excluded_path")),
        ("namespace", (False, "namespace")),
        ("document", (False, "document")),
        ("frontmatter", (False, "frontmatter")),
    ],
)
def test_automatic_anchors_are_on_only_when_every_level_allows_them(
    level: str, expected: tuple[bool, str]
) -> None:
    from dataclasses import replace

    from server.knowledge.domain.anchor_grammar import RepoScope, auto_policy

    rules = _rules(auto_anchors=level != "repository")
    if level == "namespace":
        rules = replace(rules, namespace_auto_anchors=False)  # type: ignore[type-var]
    policy = auto_policy(
        scope=RepoScope((REPO_A,), "tag"),
        source_uri="doc://guide.md",
        repo_path="docs/adr/0001.md" if level == "excluded_path" else "docs/guide.md",
        rules=rules,  # type: ignore[arg-type]
        document_flag_off=level == "document",
        frontmatter=False if level == "frontmatter" else None,
    )
    assert (policy.allowed, policy.off_by) == expected
    if level in ("repository", "excluded_path"):
        assert policy.off_repo == REPO_A
    if level == "excluded_path":
        assert policy.excluded_by == "**/adr/**"


def test_a_marker_turns_off_its_section_and_above_the_first_heading_the_document() -> None:
    from server.knowledge.domain.anchor_grammar import auto_off_sections
    from server.knowledge.domain.sections import keyed

    text = (
        "<!-- loom:auto-anchors off -->\n# Guide\n\n## A\n\n<!-- loom:auto-anchors off -->\n## B\n"
    )
    sections = keyed("doc://g.md", text, [])
    a = next(s.key for s in sections if s.path[-1:] == ("A",))
    assert auto_off_sections(text, sections) == {DOCUMENT_KEY, a}


def test_the_rules_digest_leaves_out_how_the_default_was_written() -> None:
    same = AnchorRules(document_repo=REPO_A, document_repo_ref="acme/billing")
    assert same.digest() == AnchorRules(document_repo=REPO_A).digest()
    assert AnchorRules(namespace_auto_anchors=False).digest() != AnchorRules().digest()


def test_an_exclusion_loom_no_longer_reads_is_left_out() -> None:
    from server.code.domain.index import repo_documents
    from server.knowledge.domain.anchor_grammar import RepoAnchorOptions

    options = repo_documents.Options(auto_anchor_exclude=("../x", "**/adr/**"))
    assert [g.text for g in RepoAnchorOptions.of(options).exclude] == ["**/adr/**"]
