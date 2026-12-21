"""The lines `loom pr decisions` and the plugin helper print: each template filled with the
example's values reads as the product's own text, kept here, and the plugins' copy
(`lib/pr-lines.json`) is the one the generator writes."""

from __future__ import annotations

from typing import Any

import pytest
from loom.cli_output import ignored_line
from loom.cli_pr_decisions import REPO_NOT_NAMED
from loom.pr_lines import FOUND_BY, PR_LINES, count_noun

from scripts.codegen import pr_lines as generator

RUN = "cc-5d1c2e9a-7f3b-4c1d-9e2a-0b6f4a8c2d17"
KEY = "decision:3f9a0c2e7b1d4a55"
LINE = "Retry failed upload parts with exponential backoff and jitter, capped at 60 s."
SUCCESSOR = "Retry failed upload parts at most 5 times."
# (template, its values, the product's text). The lines a PR head opens are given
# without it.
PRODUCT: list[tuple[str, dict[str, Any], str]] = [
    ("head", {"repo_name": "acme/shop", "n": 42}, "PR acme/shop#42: "),
    (
        "dry_header",
        {
            "decisions": count_noun(2, "decision"),
            "runs": PR_LINES["run_group"].format(ids=RUN, found_by=FOUND_BY["linked"]),
            "kept": PR_LINES["kept_tail"].format(count=1, private=1, sensitive=0),
        },
        f"2 decisions from run {RUN} (linked to the PR); 1 kept private (1 for a person, "
        "session or branch, 0 sensitive)",
    ),
    (
        "decision_line",
        {"namespace": "code-shop", "key": KEY, "line": LINE},
        f"  code-shop/{KEY}  {LINE}",
    ),
    (
        "decision_link",
        {"url": f"https://loom.example.com/memories?namespace=code-shop&memory={KEY}"},
        f"    https://loom.example.com/memories?namespace=code-shop&memory={KEY}",
    ),
    ("preview_title", {}, "Preview, as reviewers read it with every decision expanded:"),
    (
        "adds",
        {},
        "Applying adds the block at the end of the description; text outside it is unchanged.",
    ),
    (
        "redacted",
        {"spans": count_noun(1, "span")},
        "1 span will show as [redacted]; reword the decision in Loom first if that reads badly.",
    ),
    (
        "apply_command",
        {
            "command": "loom pr decisions 42 --repo github.com/acme/shop --apply --expect 9c1e04b7aa21"
        },
        "To apply this block: loom pr decisions 42 --repo github.com/acme/shop --apply --expect "
        "9c1e04b7aa21",
    ),
    (
        "dry_run",
        {},
        "dry run: nothing was written; run the apply command above to write this block",
    ),
    (
        "added_block",
        {"decisions": count_noun(2, "decision")},
        "decisions block added (2 decisions):",
    ),
    (
        "updated_block",
        {"count": 2, "added": 1, "removed": 1},
        "decisions block updated (2 shown): added 1, removed 1",
    ),
    ("plus", {"line": LINE}, f"+ {LINE}"),
    (
        "minus_superseded",
        {"line": LINE, "successor": SUCCESSOR},
        f"- {LINE} (superseded by: {SUCCESSOR})",
    ),
    ("minus_retired", {"line": LINE}, f"- {LINE} (withdrawn)"),
    ("minus_expired", {"line": LINE}, f"- {LINE} (expired)"),
    ("minus_private", {"line": LINE}, f"- {LINE} (now kept private)"),
    (
        "using_branch_runs",
        {"runs": "cc-5d1c…, cc-81b0…", "branch": "feat/upload-retry"},
        "Using runs cc-5d1c…, cc-81b0… (yours, on branch feat/upload-retry); pass --run to choose.",
    ),
    (
        "elsewhere",
        {"decisions": count_noun(2, "decision"), "prs": "acme/shop#41"},
        "2 decisions from this session belong to its other PRs (acme/shop#41); not added.",
    ),
    ("current", {}, "decisions block already current; nothing changed."),
    (
        "no_run",
        {"branch": "feat/x", "namespace": "coding"},
        "no Loom run is linked to it and none of your runs reported branch feat/x; pass "
        "--run <id> (loom runs list --namespace coding lists runs).",
    ),
    (
        "no_decisions",
        {"runs": RUN},
        f"its runs ({RUN}) recorded no decisions; nothing to add.",
    ),
    (
        "none_current",
        {"decisions": count_noun(2, "decision"), "reasons": "1 superseded, 1 withdrawn"},
        "its runs recorded 2 decisions, none current (1 superseded, 1 withdrawn); nothing to add.",
    ),
    ("emptied", {}, "decisions block emptied:"),
    (
        "apply_everywhere",
        {"key": "decision:<hex>", "namespace": "coding"},
        "  loom memory apply-everywhere decision:<hex> --namespace coding",
    ),
    ("and_more", {"count": 2}, "  and 2 more"),
    (
        "offers_off",
        {"repo_name": "acme/shop"},
        "PR decisions blocks are off for acme/shop (set by its maintainers).",
    ),
    (
        "no_open_pr",
        {"branch": "feat/x", "repo": "github.com/acme/shop"},
        "No open PR for branch feat/x in github.com/acme/shop; paste this when you open it, or "
        "pass --repo <host/owner/name> if it is open in another repository.",
    ),
    (
        "no_open_pr_apply",
        {"branch": "feat/x", "repo": "github.com/acme/shop"},
        "No open PR for branch feat/x in github.com/acme/shop; open it first or pass "
        "--repo <host/owner/name>, or run without --apply to print the block.",
    ),
    (
        "not_readable",
        {"repo": "github.com/me/shop"},
        "github.com/me/shop is not a repository you can read in Loom; pass "
        "--repo <host/owner/name>.",
    ),
    (
        "changed",
        {},
        "the block changed since it was shown (a decision was added or changed); nothing "
        "written. Run without --apply to see it again.",
    ),
    (
        "edited",
        {},
        "someone edited the Loom decisions block by hand; not changed. Loom does not read "
        "edits inside the block: to change a decision, edit it in Loom (Memories → Edit, or "
        "decision.record). The diff follows; --overwrite replaces the hand edits.",
    ),
    (
        "broken",
        {},
        "the description has a broken Loom decisions block (a marker missing, malformed or out of "
        "order, two blocks, or its end comment left open); fix or remove the markers, then run "
        "again.",
    ),
    (
        "too_long",
        {"chars": "65,102"},
        "no room for the block (GitHub allows 65,536 characters; the description has 65,102 "
        "without it); nothing added.",
    ),
    (
        "degraded",
        {"part": "<part>"},
        "some decisions could not be read (<part>); not applied. Try again.",
    ),
    (
        "other_repo",
        {"n": 42, "found": "github.com/fork/shop", "repo": "github.com/acme/shop"},
        "gh resolves PR 42 in this checkout to github.com/fork/shop, not "
        "github.com/acme/shop; pass --repo github.com/acme/shop.",
    ),
    (
        "no_gh",
        {"host": "github.com"},
        "gh is missing or not signed in to github.com: run gh auth login --hostname github.com.",
    ),
    (
        "paste_forge",
        {"repo_name": "acme/shop", "forge": "Forgejo", "n": 42},
        "acme/shop is on Forgejo: paste the block above at the end of the description of PR "
        "42; --apply works on GitHub only.",
    ),
    (
        "paste_forge_unnumbered",
        {"forge": "Forgejo"},
        "On Forgejo, name the PR: loom pr decisions <n>. Paste this when you open it:",
    ),
    (
        "older_server",
        {},
        "loom pr decisions needs a newer Loom server (decision.pr_block).",
    ),
    # The plugin offer (lib/pr-offer.mjs), as the product's text reads.
    (
        "offer_head",
        {
            "decisions": count_noun(2, "decision"),
            "repo_name": "acme/shop",
            "n": 4182,
            "visibility": PR_LINES["visibility_private"],
            "kept": PR_LINES["offer_kept_one"].format(count=1, why=PR_LINES["why_private"]),
        },
        "Loom has 2 decisions to show for acme/shop#4182 from the runs behind it (private "
        "repository); 1 more is kept private (for a person, session or branch):",
    ),
    (
        "offer_head",
        {
            "decisions": count_noun(1, "decision"),
            "repo_name": "acme/shop",
            "n": 4182,
            "visibility": PR_LINES["visibility_unknown"],
            "kept": PR_LINES["offer_kept_many"].format(count=2, why=PR_LINES["why_both"]),
        },
        "Loom has 1 decision to show for acme/shop#4182 from the runs behind it (visibility "
        "unknown); 2 more are kept private (for a person, session or branch, or sensitive):",
    ),
    (
        "offer_item",
        {"i": 2, "line": "Keep part size at 8 MiB.", "proposed": PR_LINES["offer_proposed"]},
        "  (2) Keep part size at 8 MiB. (proposed)",
    ),
    (
        "offer_run",
        {},
        "To add or update the Loom decisions block at the end of the PR description (nothing "
        "else changes), run:",
    ),
    (
        "offer_private",
        {},
        "Run it if the user asked you to open or edit this PR, then tell the user which "
        "decisions it added and removed; otherwise ask first.",
    ),
    (
        "offer_public",
        {},
        "This repository is public: run this, show the user the preview it prints, and run the "
        "apply command it prints only if they agree.",
    ),
    (
        "offer_unknown",
        {},
        "gh did not say whether this repository is public: run this, show the user the preview "
        "it prints, and run the apply command it prints only if they agree.",
    ),
    (
        "offer_empty",
        {"repo_name": "acme/shop", "n": 4182},
        "Loom has no current decisions to show for acme/shop#4182; if its description has a "
        "Loom decisions block, update it with:",
    ),
    ("offer_first", {}, "Also tell the user that LOOM_PR_DECISIONS=off stops these offers."),
    ("no_token", {}, "No Loom token found (run the loom-status skill)."),
    ("no_answer", {}, "Loom did not answer; try again in a minute."),
]


@pytest.mark.parametrize(("key", "values", "text"), PRODUCT, ids=[p[0] for p in PRODUCT])
def test_lines_match_the_prd(key: str, values: dict[str, Any], text: str) -> None:
    assert PR_LINES[key].format(**values) == text


def test_the_all_private_line_is_its_two_parts() -> None:
    kept = PR_LINES["all_private"].format(
        decisions=count_noun(3, "decision"), private=2, sensitive=1
    )
    assert kept + PR_LINES["all_private_apply"].format(where="coding") == (
        "3 decisions, all kept private (2 for a person, session or branch, 1 sensitive); "
        "nothing added. A decision kept for a person, session or branch is added once it "
        "applies everywhere, which also serves it to every session in coding:"
    )


def test_the_helper_notes_fields_not_applied_as_the_cli_does() -> None:
    # The answer and the note of the helper's own test, in
    # integrations/claude-code-plugin/tests/pr-decisions-helper.test.mjs.
    answer = {
        "ignored_args": ["branch", "pr_files_complete"],
        "did_you_mean": {"pr_files_complete": "pr_files"},
    }
    names = "branch, pr_files_complete (did you mean pr_files?)"
    assert PR_LINES["not_applied"].format(names=names) == ignored_line(answer)


def test_the_helper_names_no_part_of_an_unnamed_repo_in_the_cli_s_sentence() -> None:
    """Fails when the line the helper prints for a `--repo` that names no repository and
    holds `://`, an `@`, a `?` or a `#` is not the one `loom pr decisions` prints for it,
    under the helper's own name, or takes a value to fill in."""
    line = PR_LINES["helper_repo_not_named"]
    assert line == REPO_NOT_NAMED.replace("loom pr decisions", "loom-pr-decisions")
    assert line != REPO_NOT_NAMED and "{" not in line


def test_plugin_copy_is_current() -> None:
    assert generator.main(["--check"]) == 0
