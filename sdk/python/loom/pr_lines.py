"""The lines `loom pr decisions` prints, the one copy the CLI and the coding plugins'
helper share (`python -m scripts.codegen.pr_lines` writes the helper's copy,
`integrations/claude-code-plugin/lib/pr-lines.json`).

A template's `{name}` is filled by `str.format` here and by the helper's `fill`. `repo`
is `host/owner/name` and `repo_name` is `owner/name`. A line marked "PR" follows
`head`, or `head_branch` in a flow that has no PR number (no open PR, or another forge
without a number).
"""

from __future__ import annotations

from typing import Final

PR_LINES: Final[dict[str, str]] = {
    "head": "PR {repo_name}#{n}: ",
    "head_branch": "Branch {branch} of {repo_name}: ",
    "dry_header": "{decisions} from {runs}{kept}",  # PR
    # One group of `{runs}` in dry_header: the runs found one way, and that way (FOUND_BY).
    "run_group": "run {ids} ({found_by})",
    "runs_group": "runs {ids} ({found_by})",
    "kept_tail": (
        "; {count} kept private ({private} for a person, session or branch, {sensitive} sensitive)"
    ),
    "decision_line": "  {namespace}/{key}  {line}",
    "decision_link": "    {url}",
    "preview_title": "Preview, as reviewers read it with every decision expanded:",
    "adds": "Applying adds the block at the end of the description; text outside it is unchanged.",
    "updates": (
        "Applying updates the block: adds {added}, removes {removed}; text outside it is unchanged."
    ),
    "redacted": (
        "{spans} will show as [redacted]; reword the decision in Loom first if that reads badly."
    ),
    "apply_command": "To apply this block: {command}",
    "dry_run": "dry run: nothing was written; run the apply command above to write this block",
    "using_branch_runs": "Using runs {runs} (yours, on branch {branch}); pass --run to choose.",
    "elsewhere": "{decisions} from this session belong to its other PRs ({prs}); not added.",
    "added_block": "decisions block added ({decisions}):",  # PR
    "updated_block": (  # PR
        "decisions block updated ({count} shown): added {added}, removed {removed}"
    ),
    "emptied": "decisions block emptied:",  # PR
    "plus": "+ {line}",
    "minus_superseded": "- {line} (superseded by: {successor})",
    # A superseded entry whose successor the answer does not name (unreadable or private).
    "minus_superseded_hidden": "- {line} (superseded)",
    "minus_retired": "- {line} (withdrawn)",
    "minus_expired": "- {line} (expired)",
    "minus_private": "- {line} (now kept private)",
    # A removal whose `why` this client has no words for (a newer server's).
    "minus_other": "- {line}",
    "current": "decisions block already current; nothing changed.",  # PR
    "no_run": (  # PR
        "no Loom run is linked to it and none of your runs reported branch {branch}; pass "
        "--run <id> (loom runs list --namespace {namespace} lists runs)."
    ),
    # no_run in a flow with no branch: a detached HEAD, or no checkout, on another forge.
    "no_run_no_branch": (  # PR
        "no Loom run is linked to it; pass --run <id> (loom runs list --namespace {namespace} "
        "lists runs)."
    ),
    "no_decisions": "its runs ({runs}) recorded no decisions; nothing to add.",  # PR
    "none_current": (  # PR
        "its runs recorded {decisions}, none current ({reasons}); nothing to add."
    ),
    "all_private": (  # PR
        "{decisions}, all kept private ({private} for a person, session or branch, "
        "{sensitive} sensitive); nothing added."
    ),
    # Appended to all_private, on its line, when private > 0. {where}: the private keys'
    # namespace when they share one, else private_where_many.
    "all_private_apply": (
        " A decision kept for a person, session or branch is added once it applies "
        "everywhere, which also serves it to every session in {where}:"
    ),
    "private_where_many": "its namespace",
    # One line a private key, with that key's own namespace.
    "apply_everywhere": "  loom memory apply-everywhere {key} --namespace {namespace}",
    "and_more": "  and {count} more",
    "offers_off": "PR decisions blocks are off for {repo_name} (set by its maintainers).",
    "no_open_pr": (
        "No open PR for branch {branch} in {repo}; paste this when you open it, or pass "
        "--repo <host/owner/name> if it is open in another repository."
    ),
    "no_open_pr_apply": (
        "No open PR for branch {branch} in {repo}; open it first or pass "
        "--repo <host/owner/name>, or run without --apply to print the block."
    ),
    "no_branch": "No branch to look up outside a checkout; name the PR: {command}",
    "no_branch_detached": "No branch to look up on a detached HEAD; name the PR: {command}",
    "not_readable": (
        "{repo} is not a repository you can read in Loom; pass --repo <host/owner/name>."
    ),
    # not_readable's `{repo}` where nothing names a repository.
    "this_directory": "this directory",
    "changed": (  # PR
        "the block changed since it was shown (a decision was added or changed); nothing "
        "written. Run without --apply to see it again."
    ),
    "edited": (  # PR
        "someone edited the Loom decisions block by hand; not changed. Loom does not read "
        "edits inside the block: to change a decision, edit it in Loom (Memories → Edit, or "
        "decision.record). The diff follows; --overwrite replaces the hand edits."
    ),
    "edited_agent": "Show the user the diff and ask before --overwrite.",
    "broken": (  # PR
        "the description has a broken Loom decisions block (a marker missing, malformed or out of "
        "order, two blocks, or its end comment left open); fix or remove the markers, then run "
        "again."
    ),
    "too_long": (  # PR
        "no room for the block (GitHub allows 65,536 characters; the description has {chars} "
        "without it); nothing added."
    ),
    "degraded": "some decisions could not be read ({part}); not applied. Try again.",  # PR
    # The `{part}` of a degraded code DEGRADED_WORDS lacks (a newer server's).
    "degraded_part_unknown": "another part",
    "switch_unread": (  # PR
        "the repository's decisions blocks switch could not be read; not applied. Try again."
    ),
    "other_repo": "gh resolves PR {n} in this checkout to {found}, not {repo}; pass --repo {repo}.",
    "no_gh": "gh is missing or not signed in to {host}: run gh auth login --hostname {host}.",
    # The description could not be written to a file in ~/.loom for gh to read; {error}
    # is the OS's reason, with the path.
    "no_body_file": (
        "loom pr decisions: could not write the description to a file for gh ({error}); the "
        "PR is unchanged."
    ),
    "edit_timeout": (
        "gh did not answer within {seconds} s; the description may have been written. Run the "
        "command again to check."
    ),
    "paste_forge": (
        "{repo_name} is on {forge}: paste the block above at the end of the description of "
        "PR {n}; --apply works on GitHub only."
    ),
    "paste_forge_unnumbered": (
        "On {forge}, name the PR: loom pr decisions <n>. Paste this when you open it:"
    ),
    "older_server": "loom pr decisions needs a newer Loom server (decision.pr_block).",
    # The coding plugins' helper, bin/loom-pr-decisions.mjs, prints these too: it takes no
    # `--run`, `--namespace` or `--json`, and reads its token and server as the hooks do.
    "helper_usage": (
        "usage: loom-pr-decisions.mjs [<n>] [--repo host/owner/name] [--apply] "
        "[--expect <hash>] [--overwrite] [--raw]"
    ),
    "helper_error": "loom-pr-decisions: {error}",
    "no_token": "No Loom token found (run the loom-status skill).",
    "token_refused": "Loom refused the token (run the loom-status skill).",
    "no_answer": "Loom did not answer; try again in a minute.",
    # The answer's `ignored_args`, after the other lines, as the CLI's `ignored_line`
    # (loom.cli_output) notes them.
    "not_applied": "not applied by the server: {names}",
    # The helper's words for the lines above that name `--run` or a `loom` command.
    "helper_no_run": (  # PR
        "no Loom run is linked to it and none of your runs reported branch {branch}; with "
        "the Loom CLI, loom pr decisions --run <id> reads one run (loom runs list "
        "--namespace {namespace} lists runs)."
    ),
    "helper_no_run_no_branch": (  # PR
        "no Loom run is linked to it; with the Loom CLI, loom pr decisions --run <id> reads "
        "one run (loom runs list --namespace {namespace} lists runs)."
    ),
    "helper_using_branch_runs": (
        "Using runs {runs} (yours, on branch {branch}); with the Loom CLI, loom pr decisions "
        "--run <id> reads one run."
    ),
    # apply_everywhere as the op the agent calls (loom_op), not a command.
    "helper_apply_everywhere": (
        "  memory.apply_everywhere with namespace {namespace} and memory_key {key}"
    ),
    "helper_no_body_file": (
        "loom-pr-decisions: could not write the description to a file for gh ({error}); the "
        "PR is unchanged."
    ),
    # `{command}` is the helper's own, with `<n>` for the number.
    "helper_paste_forge_unnumbered": (
        "On {forge}, name the PR: {command}. Paste this when you open it:"
    ),
    "helper_older_server": "loom-pr-decisions needs a newer Loom server (decision.pr_block).",
    # The helper's words for the CLI's line (`REPO_NOT_NAMED` in loom/cli_pr_decisions.py)
    # for a `--repo` that names no repository and holds `://`, an `@`, a `?` or a `#`,
    # written or percent-encoded, or a `\`, or is a path on the machine: it holds no
    # part of the value.
    "helper_repo_not_named": (
        "--repo names no repository: pass a host/owner/name with no @, ? or #, or a URL of "
        "a host, an owner and a name with no @, ? or # after the host; loom-pr-decisions "
        "takes no other name."
    ),
    # An edited block's diff past 400 lines a side, which the helper does not print.
    "diff_too_long": "(diff too long; compare the description on GitHub)",
    # The offer the coding plugins add to the agent's context after `gh pr create` or
    # `gh pr edit` (lib/pr-offer.mjs). `{kept}` is "" or offer_kept_one or
    # offer_kept_many, whose `{why}` is a why_* line; `{visibility}` is a visibility_*
    # line; `{proposed}` is "" or offer_proposed. The instruction is offer_private on a
    # private repository, offer_public on a public one and offer_unknown when gh did not
    # say; a session's first offer ends with offer_first.
    "offer_head": (
        "Loom has {decisions} to show for {repo_name}#{n} from the runs behind it "
        "({visibility}){kept}:"
    ),
    "offer_kept_one": "; {count} more is kept private ({why})",
    "offer_kept_many": "; {count} more are kept private ({why})",
    "offer_item": "  ({i}) {line}{proposed}",
    "offer_proposed": " (proposed)",
    "offer_run": (
        "To add or update the Loom decisions block at the end of the PR description "
        "(nothing else changes), run:"
    ),
    "offer_command": "  {command}",
    "offer_private": (
        "Run it if the user asked you to open or edit this PR, then tell the user which "
        "decisions it added and removed; otherwise ask first."
    ),
    "offer_public": (
        "This repository is public: run this, show the user the preview it prints, and run "
        "the apply command it prints only if they agree."
    ),
    "offer_unknown": (
        "gh did not say whether this repository is public: run this, show the user the "
        "preview it prints, and run the apply command it prints only if they agree."
    ),
    "offer_first": "Also tell the user that LOOM_PR_DECISIONS=off stops these offers.",
    # In place of offer_head, the items and offer_run when an update empties the block.
    "offer_empty": (
        "Loom has no current decisions to show for {repo_name}#{n}; if its description has "
        "a Loom decisions block, update it with:"
    ),
    "visibility_private": "private repository",
    "visibility_public": "public repository",
    "visibility_unknown": "visibility unknown",
    "why_private": "for a person, session or branch",
    "why_sensitive": "sensitive",
    "why_both": "for a person, session or branch, or sensitive",
}
# How the answer found each run (`runs_from`), in dry_header's run groups.
FOUND_BY: Final[dict[str, str]] = {
    "linked": "linked to the PR",
    "run": "named with --run",
    "block": "named in the block",
    "branch": "yours, on branch {branch}",
}
# none_current's `{reasons}`, by `not_current` count.
REASON_WORDS: Final[dict[str, str]] = {
    "superseded": "superseded",
    "retired": "withdrawn",
    "expired": "expired",
}
# The `{part}` of the degraded line: what could not be read, never a raw code.
DEGRADED_WORDS: Final[dict[str, str]] = {
    "runs_unread": "the runs linked to the PR or on its branch",
    "registry_unread": "the repository registry",
    "decisions_unread": "decisions in {namespaces}",  # count_noun of `decisions_unread:<n>`
    "files_unread": "the PR's changed files",
    "links_unread": "the other PRs of its runs",
}
# The `{forge}` of the paste lines by the answer's `forge`; another host is named as it is.
FORGE_WORDS: Final[dict[str, str]] = {"forgejo": "Forgejo"}


def count_noun(n: int, noun: str) -> str:
    """`1 decision`, `2 decisions`; `1 span`, `2 spans`."""
    return f"{n} {noun}{'' if n == 1 else 's'}"
