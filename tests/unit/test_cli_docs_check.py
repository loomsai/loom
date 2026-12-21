"""`loom docs check` over a scripted server: the stored check printed in full with every
page of every finding and what each rule did not check, a skipped code asked again, what
counts under --codes, and exit 2 for an older server; the checkout check's batches, files
over 1 MiB, what resolves after merge, links to files the checkout holds, codes it does not
run, an unknown repository, a shallow clone and --local without its base; an anchor's
words by its reason."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli
from loom import cli_docs_check as check
from loom.cli_docs import CLI_TEXT

from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.docs_cli import (
    NoRepository,
    ScriptedServer,
    Wire,
    checkout,
    docs,
    holds_user_info,
    token,
    wiring,
)

COMMIT = "a1b2c3d4e5f6a7b8c9d0a1b2c3d4e5f6a7b8c9d0"
ORIGIN = "https://git.example/acme/api.git"
# What the lookup asks `code.repos` for in a checkout of ORIGIN, and how a line names
# the repository: its host and path, the `host/owner/name`.
ASKED = NAMED = "git.example/acme/api"


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    return wiring(monkeypatch, tmp_path)


def _repos() -> dict[str, Any]:
    row = {
        "namespace": "widgets",
        "primary_namespace": "widgets",
        "readable": True,
        "repo_key": NAMED,
        "documents": {"repo_id": "r1"},
    }
    return {"repos": [row]}


def _finding(code: str, count: int = 0, *places: str, cursor: str | None = None) -> dict[str, Any]:
    return {
        "code": code,
        "severity": "warning" if count else "info",
        "count": count,
        "sections": [
            {"source_uri": uri, "section": "Setup", "detail": f"{code} at {uri}"} for uri in places
        ],
        "next_sample_cursor": cursor,
        "remedy": f"fix {code}",
    }


def _report(
    *findings: dict[str, Any],
    run: tuple[str, ...] = check.ALL_CODES,
    skipped: dict[str, str] | None = None,
) -> dict[str, Any]:
    skipped = skipped or {}
    found = {f["code"]: f for f in findings}
    return {
        "coverage": {
            "rules_run": [c for c in run if c not in skipped],
            "rules_skipped": [*skipped],
        },
        "findings": [found.get(c) or _finding(c) for c in run if c not in skipped],
        "skipped": [f"{c}: {reason}" for c, reason in skipped.items()],
    }


def test_constants_equal_the_servers() -> None:
    from server.code.domain.index import repo_documents
    from server.knowledge.api.models_inspect import KnowledgeInspectInput
    from server.knowledge.domain import check_rules

    assert check.ALL_CODES == check_rules.CODES
    assert check.DEFAULT_CODES == check_rules.LINK_AND_ANCHOR_CODES
    assert check.CHECKOUT_CODES == check_rules.CHECKOUT_CODES
    assert check.NOT_COMPARED_REASONS == check_rules.NOT_BROKEN_REASONS
    assert check.MARKDOWN_SUFFIXES == repo_documents._MARKDOWN
    assert (check.BATCH_ENTRIES, check.BATCH_BYTES) == (
        check_rules.CHECK_TEXTS_MAX,
        check_rules.CHECK_TEXTS_BYTES_MAX,
    )
    fields = KnowledgeInspectInput.model_fields
    assert check.PAGE == fields["sample_limit"].metadata[1].le
    assert check.BUDGETS == {
        "document_budget_bytes": check_rules.DOCUMENT_BUDGET_BYTES,
        "section_budget_bytes": check_rules.SECTION_BUDGET_BYTES,
    }


@pytest.mark.parametrize(
    ("args", "key"),
    [
        ((), "cli.check.usage"),
        (("--changed", "--namespace", "team"), "cli.check.checkout_usage"),
        (("docs/a.md", "--local", "docs"), "cli.check.checkout_usage"),
        (("--changed", "main", "--local", "docs"), "cli.check.checkout_usage"),
        (("--repo", "widgets", "--namespace", "team"), "cli.scope_usage"),
        (("docs/a.md", "--repo", "widgets", "--namespace", "team"), "cli.scope_usage"),
    ],
)
def test_no_target_or_two_scopes_is_a_usage_error(
    wired: Wire, capsys: pytest.CaptureFixture[str], args: tuple[str, ...], key: str
) -> None:
    server = wired(ScriptedServer())
    code, out, err = docs(capsys, "check", *args)
    assert (code, out) == (2, "")
    assert err.strip() == CLI_TEXT[key].format(cmd="check")
    assert server.bodies == {}


def test_an_unknown_code_is_a_usage_error(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    wired(ScriptedServer())
    with pytest.raises(SystemExit) as stopped:
        docs(capsys, "check", "--namespace", "team", "--codes", "anchor_broken,near_miss")
    assert stopped.value.code == 2
    assert "unknown code near_miss" in capsys.readouterr().err


def test_default_codes_count_link_and_anchor_findings_only(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    duplicates = _finding("near_duplicate_sections", 2, "a.md", "b.md")
    server = wired(ScriptedServer(knowledge_inspect=[_report(duplicates)]))
    code, out, _ = docs(capsys, "check", "--namespace", "team")
    assert code == 0
    assert out.splitlines()[0] == "team: document checks"
    assert "near_duplicate_sections  warning  documents: 2  not counted (--codes)" in out
    assert "  a.md › Setup  near_duplicate_sections at a.md" in out
    assert out.splitlines()[-1] == CLI_TEXT["cli.check.summary_clean"]
    (sent,) = server.sent("knowledge.inspect")
    assert sent["namespace"] == "team" and sent["sample_limit"] == check.PAGE
    assert (sent["document_budget_bytes"], sent["section_budget_bytes"]) == (32_768, 8_192)

    broken = _finding("anchor_broken", 1, "c.md")
    wired(ScriptedServer(knowledge_inspect=[_report(broken, duplicates)]))
    code, out, _ = docs(capsys, "check", "--namespace", "team")
    assert code == 1
    assert "anchor_broken  warning  documents: 1  counts" in out
    assert "  remedy: fix anchor_broken" in out
    assert out.splitlines()[-1] == "findings that count: anchor_broken"


def test_codes_flag_sets_what_counts(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    broken = _finding("anchor_broken", 1, "c.md")
    duplicates = _finding("near_duplicate_sections", 2, "a.md", "b.md")
    wired(ScriptedServer(knowledge_inspect=[_report(broken, duplicates)]))
    code, out, _ = docs(
        capsys, "check", "--namespace", "team", "--codes", "near_duplicate_sections"
    )
    assert code == 1
    assert "anchor_broken  warning  documents: 1  not counted (--codes)" in out
    assert out.splitlines()[-1] == "findings that count: near_duplicate_sections"


def test_an_older_server_without_a_code_exits_2(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    older = _report(run=check.ALL_CODES[:5])
    wired(ScriptedServer(knowledge_inspect=[older]))
    code, out, err = docs(capsys, "check", "--namespace", "team")
    assert (code, out) == (2, "")
    assert err.strip() == (
        "this server does not run the document check near_duplicate_sections; nothing was checked"
    )


def test_an_older_server_ignoring_the_budgets_exits_2(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    older = {**_report(), "ignored_args": ["document_budget_bytes", "section_budget_bytes"]}
    wired(ScriptedServer(knowledge_inspect=[older]))
    code, _, err = docs(capsys, "check", "--namespace", "team")
    assert code == 2
    assert (
        "does not support document_budget_bytes, section_budget_bytes; nothing was checked" in err
    )


def test_every_page_of_a_finding_is_printed(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _report(_finding("document_link_broken", 3, "a.md", cursor="c1"))
    pages = [
        _report(
            _finding("document_link_broken", 3, "b.md", cursor="c2"), run=("document_link_broken",)
        ),
        _report(_finding("document_link_broken", 3, "c.md"), run=("document_link_broken",)),
    ]
    server = wired(ScriptedServer(knowledge_inspect=[first, *pages]))
    code, out, _ = docs(capsys, "check", "--namespace", "team")
    assert code == 1
    places = [x for x in out.splitlines() if "document_link_broken at" in x]
    assert places == [
        f"  {u} › Setup  document_link_broken at {u}" for u in ("a.md", "b.md", "c.md")
    ]
    sent = server.sent("knowledge.inspect")[1:]
    assert [(s["finding"], s["sample_cursor"]) for s in sent] == [
        ("document_link_broken", "c1"),
        ("document_link_broken", "c2"),
    ]


def test_a_skipped_code_is_asked_again_alone(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a code the full report skipped for its inline bound reads as clean, or
    when one skipped again in its own report does not end the check with exit 2."""
    first = _report(
        skipped={"near_duplicate_sections": "over the inline bound", "anchor_broken": "x"}
    )
    again = [
        _report(run=("anchor_broken",), skipped={"anchor_broken": "RuntimeError"}),
        _report(_finding("near_duplicate_sections", 2, "a.md"), run=("near_duplicate_sections",)),
    ]
    server = wired(ScriptedServer(knowledge_inspect=[first, *again]))
    code, out, _ = docs(capsys, "check", "--namespace", "team")
    assert code == 2
    sent = server.sent("knowledge.inspect")[1:]
    assert [s["finding"] for s in sent] == ["anchor_broken", "near_duplicate_sections"]
    assert "near_duplicate_sections  warning  documents: 2  not counted (--codes)" in out
    assert "anchor_broken: not checked: RuntimeError" in out
    assert out.index("anchor_invalid") < out.index("near_duplicate_sections")


def test_a_finding_prints_what_its_rule_did_not_check(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a rule that ran without checking some documents (their parse record
    older than this release) prints as a clean count with nothing said, or when the reason
    a code was skipped before it ran alone is printed as a note of its finding."""
    not_yet = "3 documents were not checked: their parse record is older than this release"
    first = _report(skipped={"near_duplicate_sections": "over the inline bound"})
    first["skipped"] += [f"document_link_broken: {not_yet}"] * 2
    again = _report(_finding("near_duplicate_sections"), run=("near_duplicate_sections",))
    again["skipped"] = ["near_duplicate_sections: 4 documents were not compared"]
    wired(ScriptedServer(knowledge_inspect=[first, again]))
    code, out, _ = docs(capsys, "check", "--namespace", "team")
    assert code == 0
    lines = out.splitlines()
    at = lines.index("document_link_broken  info  documents: 0")
    assert lines[at + 1 : at + 3] == [
        f"  note: {not_yet}",
        "derived_from_gone  info  documents: 0",
    ]
    at = lines.index("near_duplicate_sections  info  documents: 0")
    assert lines[at + 1] == "  note: 4 documents were not compared"
    assert "over the inline bound" not in out


def test_a_code_that_does_not_apply_to_one_document_is_not_checked(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when anchor_precision_low, which a report of one document leaves out, reads as
    clean, or exits 0 when --codes names it."""
    reason = "a report of one document does not judge a repository"
    one = _report(run=tuple(c for c in check.ALL_CODES if c != "anchor_precision_low"))
    one["skipped"] = [f"anchor_precision_low: {reason}"]
    for codes, exit_code in (((), 0), (("--codes", "anchor_precision_low"), 2)):
        server = wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[one]))
        code, out, _ = docs(capsys, "check", "docs/a.md", "--repo", "widgets", *codes)
        assert code == exit_code
        assert f"anchor_precision_low: not checked: {reason}" in out.splitlines()
        (sent,) = server.sent("knowledge.inspect")
        assert sent["source_uri"] == "repo-doc:r1:docs/a.md"


def test_a_star_tokens_repository_is_listed_in_the_code_plane_and_read_in_its_org(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `*` token's `docs check --repo` lists repositories in the org the
    default route answers, not with no org (the code plane's, which the server takes), or
    reads the repository's documents in any org but its row's."""
    claims = {"sub": "dana", "org": "*", "namespaces": ["*"], "roles": ["admin"]}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    monkeypatch.setenv("LOOM_API_KEY", f"e30.{payload}.sig")
    monkeypatch.setattr(
        "tests.unit.docs_cli.default_namespace_reply",
        lambda _: httpx.Response(200, json={"org": "acme", "namespace": "team", "readable": []}),
    )
    row = {**_repos()["repos"][0], "org": "code-org"}
    for target in ((), ("docs/a.md",)):
        server = wired(ScriptedServer(code_repos=[{"repos": [row]}], knowledge_inspect=[_report()]))
        assert cli.main(["docs", "check", *target, "--repo", "widgets"]) == 0
        assert [b["org"] for b in server.sent("code.repos")] == [""]
        assert [b["org"] for b in server.sent("knowledge.inspect")] == ["code-org"]
    capsys.readouterr()


def test_the_tokens_default_is_named_only_where_the_document_takes_it(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a target that names its namespace prints the line naming the token's
    default, or when one that names none is read anywhere but the default, unnamed."""
    monkeypatch.setenv("LOOM_API_KEY", token("team"))
    server = wired(ScriptedServer(knowledge_inspect=[_report(), _report()]))
    _, _, err = docs(capsys, "check", "knowledge:other/a.md")
    assert "default" not in err
    _, _, err = docs(capsys, "check", "a.md")
    assert "loom docs check: namespace team, this token's default" in err
    assert [b["namespace"] for b in server.sent("knowledge.inspect")] == ["other", "team"]


def test_low_precision_counts_repositories(wired: Wire, capsys: pytest.CaptureFixture[str]) -> None:
    low = {
        **_finding("anchor_precision_low", 1),
        "repositories": [
            {
                "repo": "r1",
                "dimension": "channel",
                "value": "automatic",
                "precision": 0.4,
                "closed": 10,
                "remedy": "turn automatic anchors off",
            }
        ],
    }
    wired(ScriptedServer(knowledge_inspect=[_report(low)]))
    code, out, _ = docs(capsys, "check", "--namespace", "team")
    assert code == 0
    assert "anchor_precision_low  warning  repositories: 1  not counted (--codes)" in out
    assert "  r1: automatic 40%" in out


@pytest.mark.parametrize(
    ("state", "reason", "key"),
    [
        ("missing", "", "missing"),
        ("unresolved", "not_found", "unresolved"),
        ("unresolved", "ambiguous", "ambiguous"),
        *(("unresolved", reason, reason) for reason in check.NOT_COMPARED_REASONS),
    ],
)
def test_an_anchor_is_worded_by_its_reason_before_its_state(
    state: str, reason: str, key: str
) -> None:
    """Fails when an anchor compared at no indexed head reads as naming nothing."""
    anchor = {"declared": "#x", "channel": "inline", "kind": "symbol", "state": state}
    assert (
        check._anchor_fields({**anchor, "reason": reason})["state"]
        == (CLI_TEXT[f"cli.check.state.{key}"])
    )


def test_a_repository_check_prints_its_check_state_and_precision(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    buckets = [
        {
            "dimension": "channel",
            "value": "automatic",
            "by_text": 4,
            "by_confirm": 6,
            "precision": 0.4,
        },
        {
            "dimension": "state",
            "value": "missing",
            "by_text": 1,
            "by_confirm": 0,
            "precision": None,
        },
    ]
    repository = {
        "repo": "r1",
        "checked": {
            "code_namespace": "widgets",
            "note": "Loom has checked widgets up to a1b2c3d4e5f6",
        },
        "precision": {
            "window_days": 30,
            "buckets": buckets,
            "confirms": {"confirms": 6, "agent_share": 0.5},
            "open_over_window": 2,
        },
    }
    server = wired(
        ScriptedServer(
            code_repos=[_repos()], knowledge_inspect=[{**_report(), "repositories": [repository]}]
        )
    )
    code, out, _ = docs(capsys, "check", "--repo", "widgets", "--json")
    assert code == 0 and json.loads(out)["mode"] == "stored"
    assert server.sent("knowledge.inspect")[0]["namespace"] == "widgets"
    totals = {
        "anchored_documents": 3,
        "anchors": [
            {"state": "fresh", "channel": "inline", "anchors": 7, "tracking": 7},
            {"state": "missing", "channel": "frontmatter", "anchors": 1, "tracking": 1},
        ],
    }
    answer = {**_report(), "repositories": [repository], "anchors": totals}
    wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[answer]))
    code, out, _ = docs(capsys, "check", "--repo", "widgets")
    assert "Loom has checked widgets up to a1b2c3d4e5f6" in out
    assert (
        "anchors of 3 documents by state and channel: fresh inline 7 · missing frontmatter 1"
    ) in out
    assert "  precision over 30 days: automatic 40% (10)" in out
    assert "  confirms: 6, by agents or unattended 50% · open longer than 30 days: 2" in out


# ---------------------------------------------------------------- a checkout's Markdown


def _text_result(path: str, **more: Any) -> dict[str, Any]:
    return {
        "repo": "widgets",
        "repo_path": path,
        "known": True,
        "selected": True,
        "indexed_commit": COMMIT,
        "anchors": [],
        "warnings": [],
        "links_broken": [],
        **more,
    }


def _anchor(declared: str, kind: str, *, path: str = "", glob_re2: str = "") -> dict[str, Any]:
    return {
        "section": "Setup",
        "anchor": {
            "declared": declared,
            "channel": "inline",
            "kind": kind,
            "state": "missing",
            "reason": "",
        },
        "glob_re2": glob_re2,
        "declared_path": path,
        "finding": "anchor_broken",
    }


@pytest.fixture
def branch(wired: Wire, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout of widgets on main, with docs/a.md changed and docs/new.md and
    src/new.py added since; the current directory."""
    root = tmp_path / "widgets"
    checkout(root, ORIGIN, {"docs/a.md": "# A\n", "README.md": "# R\n", "docs/old.md": "# O\n"})
    (root / "docs/a.md").write_text("# A\n\nchanged\n")
    (root / "docs/new.md").write_text("# New\n")
    (root / "src").mkdir()
    (root / "src/new.py").write_text("def settle(): ...\n")
    monkeypatch.chdir(root)
    return root


def test_the_changed_markdown_files_are_sent_with_the_checkout_repository(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = {"check_results": [_text_result("docs/a.md"), _text_result("docs/new.md")]}
    server = wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[answer]))
    code, out, _ = docs(capsys, "check", "--changed", "main")
    assert code == 0
    (sent,) = server.sent("knowledge.inspect")
    assert (sent["namespace"], sent["sample_limit"]) == ("widgets", 0)
    assert [(t["repo"], t["repo_path"]) for t in sent["check_texts"]] == [
        ("widgets", "docs/a.md"),
        ("widgets", "docs/new.md"),
    ]
    assert sent["check_texts"][0]["content"] == "# A\n\nchanged\n"
    assert server.sent("code.repos")[0]["repo"] == ASKED
    assert out.splitlines()[0].startswith("widgets: 2 Markdown files of this checkout")
    assert out.splitlines()[-1] == CLI_TEXT["cli.check.summary_clean"]


def test_batches_hold_at_most_50_files_and_1_mib() -> None:
    small = [check._Text(f"{i}.md", "x", 1) for i in range(120)]
    assert [len(b) for b in check._batches(small)] == [50, 50, 20]
    big = [
        check._Text("a.md", "", 600_000),
        check._Text("b.md", "", 448_576),
        check._Text("c.md", "", 1),
        check._Text("d.md", "", check.BATCH_BYTES),
    ]
    assert [[t.path for t in b] for b in check._batches(big)] == [
        ["a.md", "b.md"],
        ["c.md"],
        ["d.md"],
    ]


def test_a_file_over_1_mib_is_an_error_by_name_and_the_rest_are_checked(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (branch / "docs/big.md").write_text("é" * (check.BATCH_BYTES // 2) + "x")
    answer = {"check_results": [_text_result("docs/a.md"), _text_result("docs/new.md")]}
    server = wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[answer]))
    code, _, err = docs(capsys, "check", "--changed", "main")
    assert code == 2
    assert "docs/big.md: over 1 MiB, not checked" in err
    (sent,) = server.sent("knowledge.inspect")
    assert [t["repo_path"] for t in sent["check_texts"]] == ["docs/a.md", "docs/new.md"]


def test_resolves_after_merge_for_file_glob_and_symbol(branch: Path) -> None:
    at = check._Checkout(
        str(branch), frozenset({"src/new.py", "docs/a.md"}), frozenset({"src/new.py", "docs/a.md"})
    )
    assert check.resolves_after_merge(_anchor("src/new.py", "file", path="src/new.py"), at)
    assert not check.resolves_after_merge(_anchor("src/gone.py", "file", path="src/gone.py"), at)
    # a file git ignores stays behind when the branch merges, as a glob would leave it
    (branch / "src/built.py").write_text("x = 1\n")
    assert not check.resolves_after_merge(_anchor("src/built.py", "file", path="src/built.py"), at)
    (branch.parent / "outside.md").write_text("# not the checkout's\n")
    assert not check.resolves_after_merge(_anchor("../x", "file", path="../outside.md"), at)
    assert check.resolves_after_merge(_anchor("src/**", "glob", glob_re2="^src/.*"), at)
    assert not check.resolves_after_merge(_anchor("lib/**", "glob", glob_re2="^lib/.*"), at)
    assert not check.resolves_after_merge(_anchor("lib/**", "glob", glob_re2="(unclosed"), at)
    settle = _anchor("src/new.py#settle", "symbol", path="src/new.py")
    assert check.resolves_after_merge(settle, at)
    # a file of the checkout the branch did not change holds no new symbol
    assert not check.resolves_after_merge(_anchor("README.md#x", "symbol", path="README.md"), at)
    assert not check.resolves_after_merge(_anchor("#settle", "symbol"), at)


def test_a_broken_anchor_the_branch_brings_does_not_count(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fresh = _anchor("src/billing.py", "file", path="src/billing.py")
    fresh = {**fresh, "anchor": {**fresh["anchor"], "state": "fresh"}, "finding": ""}
    anchors = [
        fresh,
        _anchor("src/new.py#settle", "symbol", path="src/new.py"),
        _anchor("src/gone.py", "file", path="src/gone.py"),
    ]
    answer = {
        "check_results": [_text_result("docs/a.md", anchors=anchors), _text_result("docs/new.md")]
    }
    wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[answer]))
    code, out, _ = docs(capsys, "check", "--changed", "main")
    assert code == 1
    assert (
        "  anchor_broken  docs/a.md › Setup  `src/new.py#settle` (inline symbol): missing — nothing "
        "at the indexed head; resolves after merge"
    ) in out
    assert (
        "  anchor_broken  docs/a.md › Setup  `src/gone.py` (inline file): missing — nothing at the "
        "indexed head  counts"
    ) in out
    # every anchor of a checked file is printed; one that resolves counts nothing
    assert "  docs/a.md › Setup  `src/billing.py` (inline file): fresh" in out.splitlines()
    assert out.splitlines()[-1] == "findings that count: anchor_broken"


def test_an_anchor_of_a_repository_not_indexed_says_it_was_not_compared(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    anchor = _anchor("#settle", "symbol")
    declared = {**anchor["anchor"], "state": "unresolved", "reason": "not_indexed"}
    anchor = {**anchor, "anchor": declared, "finding": ""}
    answer = {
        "check_results": [
            _text_result("docs/a.md", anchors=[anchor], indexed_commit=""),
            _text_result("docs/new.md", indexed_commit=""),
        ]
    }
    wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[answer]))
    code, out, _ = docs(capsys, "check", "--changed", "main")
    assert code == 0
    assert out.splitlines()[0].endswith("against the code indexed at no commit yet")
    assert (
        "  docs/a.md › Setup  `#settle` (inline symbol): not compared — the repository is not "
        "indexed yet"
    ) in out.splitlines()


def test_a_link_to_a_file_in_the_checkout_is_not_broken(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (branch / ".git/info/exclude").write_text("docs/built.md\n")
    (branch / "docs/built.md").write_text("# Built\n")
    links = [
        {"section": "Setup", "line": 3, "link": "old.md", "target_path": "docs/old.md"},
        {"section": "Setup", "line": 4, "link": "gone.md", "target_path": "docs/gone.md"},
        {"section": "", "line": 5, "link": "../../x.md", "target_path": "../x.md"},
        {"section": "", "line": 6, "link": "built.md", "target_path": "docs/built.md"},
    ]
    cut = "document_link_broken: links into other namespaces past the first 5000 were not checked"
    answer = {
        "check_results": [
            _text_result("docs/a.md", links_broken=links),
            _text_result("docs/new.md"),
        ],
        "skipped": [cut, "listed: not read with check_texts"],
    }
    wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[answer]))
    code, out, _ = docs(capsys, "check", "--changed", "main")
    assert code == 1
    assert "old.md`" not in out
    # a file git ignores is not the branch's: a link to it stays broken
    assert "  document_link_broken  docs/a.md:6  link to `built.md`" in out
    assert out.splitlines()[-2] == cut
    assert "listed:" not in out
    assert (
        "  document_link_broken  docs/a.md:4 › Setup  link to `gone.md`: no Loom document there  counts"
        in out
    )
    assert (
        "  document_link_broken  docs/a.md:5  link to `../../x.md`: no Loom document there  counts"
        in out
    )


def test_local_checks_the_markdown_files_under_the_paths(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    warnings = [
        {"code": "bad_syntax", "declared": "x#", "channel": "inline", "section": "", "text": "bad"}
    ]
    answer = {
        "check_results": [
            _text_result("docs/a.md", warnings=warnings, selected=False),
            _text_result("docs/new.md"),
            _text_result("docs/old.md"),
        ]
    }
    server = wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[answer]))
    code, out, _ = docs(capsys, "check", "--local", "docs", "--repo", "widgets")
    assert code == 1
    (sent,) = server.sent("knowledge.inspect")
    assert [t["repo_path"] for t in sent["check_texts"]] == [
        "docs/a.md",
        "docs/new.md",
        "docs/old.md",
    ]
    assert (
        "docs/a.md  (the repository's document paths do not select it: it is not a document)" in out
    )
    assert "  anchor_invalid  docs/a.md  bad  counts" in out


@pytest.mark.parametrize("mode", [("--changed", "main"), ("--local", "docs")])
def test_a_code_the_checkout_check_does_not_run_is_refused(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str], mode: tuple[str, str]
) -> None:
    """Fails when a CI job that asks a checkout check for a code it never runs passes
    with nothing checked."""
    server = wired(ScriptedServer())
    code, out, err = docs(capsys, "check", *mode, "--codes", "anchor_broken,derived_from_gone")
    assert (code, out) == (2, "")
    assert err.strip() == CLI_TEXT["cli.check.checkout_codes"].format(
        codes="derived_from_gone", checked=", ".join(check.CHECKOUT_CODES)
    )
    assert server.bodies == {}


def test_local_without_the_base_counts_untracked_files_as_the_branchs(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when --local, which needs no base, refuses a checkout that does not hold
    one (a shallow clone), or reads a tracked file as one the branch changed."""
    subprocess.run(["git", "branch", "-q", "-m", "work"], cwd=branch, check=True)
    anchors = [
        _anchor("src/new.py#settle", "symbol", path="src/new.py"),
        _anchor("docs/a.md#x", "symbol", path="docs/a.md"),
    ]
    answer = {"check_results": [_text_result("docs/a.md", anchors=anchors)]}
    wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[answer]))
    code, out, err = docs(capsys, "check", "--local", "docs/a.md")
    assert code == 1
    assert err.strip() == CLI_TEXT["cli.check.local_no_base"].format(base="main")
    assert "`src/new.py#settle` (inline symbol): missing — nothing at the indexed head; " in out
    assert "`docs/a.md#x` (inline symbol): missing — nothing at the indexed head  counts" in out
    # --changed reads its files from the base, so it still needs it
    code, _, err = docs(capsys, "check", "--changed")
    assert code == 2
    assert err.strip() == CLI_TEXT["cli.check.no_base"].format(base="main")


def test_a_symbolic_link_to_nothing_is_named_and_left_out(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (branch / "docs/link.md").symlink_to("gone.md")
    answer = {"check_results": [_text_result("docs/a.md"), _text_result("docs/new.md")]}
    server = wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[answer]))
    code, _, err = docs(capsys, "check", "--changed", "main")
    assert code == 0
    assert err.strip() == CLI_TEXT["cli.check.dangling"].format(path="docs/link.md")
    (sent,) = server.sent("knowledge.inspect")
    assert [t["repo_path"] for t in sent["check_texts"]] == ["docs/a.md", "docs/new.md"]


def test_an_older_server_ignoring_check_texts_exits_2(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    older = {**_report(), "ignored_args": ["check_texts"]}
    wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[older]))
    code, out, err = docs(capsys, "check", "--changed", "main")
    assert (code, out) == (2, "")
    assert err.strip() == "this server does not support check_texts; nothing was checked"


def test_an_unknown_repository_exits_2(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(code_repos=[{"repos": []}]))
    code, _, err = docs(capsys, "check", "--changed", "main")
    assert code == 2
    assert err.strip() == f"loom docs check: {NAMED}: unknown to this server, or you cannot read it"
    assert server.sent("knowledge.inspect") == []

    unknown = {
        "check_results": [
            _text_result("docs/a.md", known=False),
            _text_result("docs/new.md", known=False),
        ]
    }
    wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[unknown]))
    code, _, err = docs(capsys, "check", "--changed", "main")
    assert code == 2
    assert err.count("unknown to this server, or you cannot read it") == 1


@pytest.mark.parametrize("mode", [("--changed", "main"), ("--local", "docs")])
def test_the_checkouts_repository_is_asked_for_and_named_without_its_origins_user_info(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str], mode: tuple[str, ...]
) -> None:
    """Fails when `code.repos` is asked for more of an origin whose URL holds user info
    than its host and path, or when the line for a repository the server does not know
    names it otherwise than by its `host/owner/name`."""
    origin = ORIGIN.replace("://", "://ci:made-up@")
    subprocess.run(["git", "remote", "set-url", "origin", origin], cwd=branch, check=True)
    server = wired(NoRepository())
    code, out, err = docs(capsys, "check", *mode)
    assert (code, out) == (2, "")
    assert [sent["repo"] for sent in server.sent("code.repos")] == [ASKED]
    assert err == f"loom docs check: {NAMED}: unknown to this server, or you cannot read it\n"
    assert not holds_user_info(server, out, err)


NO_IDENTITY = "https://made/up@git.example/acme/api.git"


@pytest.mark.parametrize("named", ["origin", "--repo"])
def test_a_repository_reference_with_no_identity_is_not_sent_or_printed(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str], named: str
) -> None:
    """Fails when the checkout check, for an origin or a `--repo` whose reduction holds
    an `@` in a part, sends a request, prints a part of the value, says the server does
    not know the repository, or ends otherwise than with exit 2 and the line that names
    what `--repo` takes. The server here lists one readable repository."""
    if named == "origin":
        subprocess.run(["git", "remote", "set-url", "origin", NO_IDENTITY], cwd=branch, check=True)
    server = wired(ScriptedServer(code_repos=[_repos()], knowledge_inspect=[_report()]))
    typed = ("--repo", NO_IDENTITY) if named == "--repo" else ()
    code, out, err = docs(capsys, "check", "--changed", "main", *typed)
    assert (code, out) == (2, "")
    assert err == (
        "loom docs check: --repo, or without it the origin of this checkout, names no "
        "repository; pass --repo with the host and path of the repository (no @, ? or #), "
        "its repo:<id> or its code namespace\n"
    )
    assert "made" not in err and "unknown to this server" not in err
    assert server.bodies == {}


def test_a_checkout_whose_origin_has_a_path_of_one_part_is_named_by_its_host_and_path(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the checkout check, in a checkout whose origin is a URL with a path of
    one part, sends a request or ends otherwise than with exit 2 and the line that says
    what `--repo` takes; or when the first form that line offers, the host and path of
    the repository, is refused, is asked of `code.repos` otherwise than as given, or
    does not check the files of the repository the server lists for it. Such a
    repository has no id, so its host and path is the name a reference gives it."""
    origin = "https://ci:made-up@git.example/api.git"
    subprocess.run(["git", "remote", "set-url", "origin", origin], cwd=branch, check=True)
    row = {
        "namespace": "api",
        "primary_namespace": "api",
        "readable": True,
        "repo_key": "git.example/api",
        "documents": {"repo_id": ""},
    }
    answer = {"check_results": [_text_result("docs/a.md"), _text_result("docs/new.md")]}
    server = wired(ScriptedServer(code_repos=[{"repos": [row]}], knowledge_inspect=[answer]))
    assert docs(capsys, "check", "--changed", "main") == (
        2,
        "",
        "loom docs check: --repo, or without it the origin of this checkout, names no "
        "repository; pass --repo with the host and path of the repository (no @, ? or #), "
        "its repo:<id> or its code namespace\n",
    )
    assert server.bodies == {}
    code, out, err = docs(capsys, "check", "--changed", "main", "--repo", "git.example/api")
    assert (code, err) == (0, "")
    assert [sent["repo"] for sent in server.sent("code.repos")] == ["git.example/api"]
    (sent,) = server.sent("knowledge.inspect")
    assert sent["namespace"] == "api"
    assert [t["repo_path"] for t in sent["check_texts"]] == ["docs/a.md", "docs/new.md"]
    assert not holds_user_info(server, out, err)


def test_a_shallow_clone_without_the_base_exits_2(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer())
    code, _, err = docs(capsys, "check", "--changed", "origin/main")
    assert code == 2
    assert err.strip() == CLI_TEXT["cli.check.no_base"].format(base="origin/main")
    assert server.bodies == {}


def test_the_merge_base_walk_has_the_listing_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a long history's merge base, past the timeout of a read of refs, reads as
    a base the checkout does not hold."""
    from loom import _checkout

    calls: list[tuple[list[str], float]] = []

    def git(args: list[str], cwd: str | None = None, timeout: float = 0.0) -> str:
        calls.append((list(args), timeout))
        return COMMIT

    monkeypatch.setattr(_checkout, "git", git)
    assert _checkout.branch_base("/widgets", "origin/main") == COMMIT
    assert calls == [(["merge-base", "HEAD", "origin/main"], _checkout.LIST_TIMEOUT_S)]


def test_no_changed_markdown_file_checks_nothing(
    wired: Wire, branch: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (branch / "docs/new.md").unlink()
    subprocess.run(["git", "checkout", "-q", "--", "docs/a.md"], cwd=branch, check=True)
    server = wired(ScriptedServer())
    code, out, _ = docs(capsys, "check", "--changed", "main")
    assert (code, out.strip()) == (0, CLI_TEXT["cli.check.no_files"])
    assert server.bodies == {}
    # under --json the line goes to standard error and the answer is still one object
    code, out, err = docs(capsys, "check", "--changed", "main", "--json")
    assert (code, err.strip()) == (0, CLI_TEXT["cli.check.no_files"])
    assert json.loads(out) == {"mode": "checkout", "answers": [], "counted": [], "exit": 0}


def test_a_stored_check_prints_the_notes_of_every_call_once(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """A report made from two calls whose answers name the same part: each line once,
    after the summary. Under `--json` the object holds the answers, so no note is
    printed. Fails when a line is missing or repeated for each call, or when the notes
    change standard output."""

    def calls(**noted: Any) -> list[dict[str, Any]]:
        more = {"degraded": ["zz_part", "zz_other"]} if noted else {}
        page = _report(_finding("document_link_broken", 2, "b.md"), run=("document_link_broken",))
        first = _report(_finding("document_link_broken", 2, "a.md", cursor="c1"))
        return [{**first, **noted}, {**page, **more}]

    wired(ScriptedServer(knowledge_inspect=calls()))
    code, plain, err = docs(capsys, "check", "--namespace", "team")
    assert (code, err) == (1, "") and "b.md" in plain
    wired(ScriptedServer(knowledge_inspect=calls(**NOTED)))
    assert docs(capsys, "check", "--namespace", "team") == (
        1,
        plain,
        NOTES + "degraded: zz_other\n",
    )
    wired(ScriptedServer(knowledge_inspect=calls(**NOTED)))
    code, out, err = docs(capsys, "check", "--namespace", "team", "--json")
    assert (code, err) == (1, "") and json.loads(out)["answers"] == calls(**NOTED)


def test_a_checkout_check_prints_the_notes_of_every_batch_once(
    wired: Wire,
    branch: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two changed files sent in two batches whose answers name the same part: each line
    once, after the summary; under `--json` the object holds the answers and no note is
    printed."""
    monkeypatch.setattr(check, "BATCH_ENTRIES", 1)

    def batches(**noted: Any) -> list[dict[str, Any]]:
        more = {"degraded": ["zz_part", "zz_other"]} if noted else {}
        return [
            {"check_results": [_text_result("docs/a.md")], **noted},
            {"check_results": [_text_result("docs/new.md")], **more},
        ]

    def server(**noted: Any) -> ScriptedServer:
        return ScriptedServer(code_repos=[_repos()], knowledge_inspect=batches(**noted))

    wired(server())
    code, plain, err = docs(capsys, "check", "--changed", "main")
    assert (code, err) == (0, "") and plain.startswith("widgets: 2 Markdown files")
    sent = wired(server(**NOTED))
    assert docs(capsys, "check", "--changed", "main") == (0, plain, NOTES + "degraded: zz_other\n")
    assert len(sent.sent("knowledge.inspect")) == 2
    wired(server(**NOTED))
    code, out, err = docs(capsys, "check", "--changed", "main", "--json")
    assert (code, err) == (0, "") and json.loads(out)["answers"] == batches(**NOTED)
