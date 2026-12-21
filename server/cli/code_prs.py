"""`loom code backfill-prs` (GitHub, Forgejo, or the mirror's git history) and the GitHub
history backfills: reviews, items and assignees."""

from __future__ import annotations

import argparse
import getpass
import sys
from typing import Any

from server.cli._ch import connect_code_plane
from server.cli.code_run import _note, _repo_cfg
from server.core.datetimes import naive_utc_now


def _cli_actor() -> str:
    """What the audit rows of a history backfill name as their writer: the operator who
    ran it."""
    return f"cli:{getpass.getuser()}"


async def _backfill_prs(args: argparse.Namespace) -> int:
    from server.clients.github import RateLimited
    from server.code.store.index import CodeRepo
    from server.code.workers.pr_history import walk_window
    from server.core.ch import get_client
    from server.settings import settings

    cfg = _repo_cfg(args)
    if cfg.pr_source == "forgejo":
        return await _backfill_prs_forgejo(args, cfg)
    if cfg.pr_source == "git":
        return await _backfill_prs_git(args, cfg)
    if not cfg.pr_source:
        from server.code.workers.pr_history import no_source_note

        print(f"backfill-prs: {no_source_note(cfg)}", file=sys.stderr)
        return 2
    if not cfg.github_token:
        # Same policy as the code_pr_history worker: public repos read fine
        # anonymously, but at 60 req/h a day of ClickHouse merges (~100 PRs,
        # one files-fetch each) will hit the limit and the run stops on the
        # resumable day cursor. Say so instead of refusing.
        print(
            "no LOOM_CODE_GITHUB_TOKEN — using the anonymous GitHub API (60 req/h); "
            "expect rate-limit stops, re-run to resume",
            file=sys.stderr,
        )
    await connect_code_plane(get_client(), args)
    # The entry's own namespace, as the Forgejo walk and the other backfills write: with
    # no --namespace, _repo_cfg may answer the first configured entry.
    step = await walk_window(
        cfg,
        CodeRepo(),
        months=args.months or settings.code_pr_backfill_months,
        max_prs=args.max_prs,
        progress=print,
        actor=_cli_actor(),
    )
    if isinstance(step.error, RateLimited):
        print(f"{step.error}; resume later — cursor kept at {step.resume_day}", file=sys.stderr)
        return 1
    if step.error is not None:
        print(f"github error on {step.resume_day}: {step.error}", file=sys.stderr)
        return 1
    print(f"backfill-prs: {step.prs} PRs; next resume day {step.resume_day}")
    _note(prs=step.prs, resume_day=step.resume_day)
    return 0


async def _backfill_prs_git(args: argparse.Namespace, cfg: Any) -> int:
    """The worker's git-history read over the whole window back `--months`, up to the
    indexed head; the worker's cursor stays where it is."""
    from server.code.app.index import erasing
    from server.code.store.index import CodeRepo
    from server.code.workers.pr_history import CodePrHistoryResult, sync_git
    from server.core.ch import get_client
    from server.settings import settings

    await connect_code_plane(get_client(), args)
    if await erasing.being_erased(cfg.org, cfg.namespace):
        print(f"backfill-prs: {cfg.label}: an erasure is purging the namespace", file=sys.stderr)
        return 1
    result = CodePrHistoryResult()
    months = args.months or settings.code_pr_backfill_months
    read = await sync_git(cfg, CodeRepo(), result, backfill_months=months)
    _note(prs=result.prs_upserted)
    if not read:
        print(f"backfill-prs: {result.note}", file=sys.stderr)
        return 1
    print(f"backfill-prs: {result.prs_upserted} PRs from the git history")
    return 0


async def _backfill_prs_forgejo(args: argparse.Namespace, cfg: Any) -> int:
    """Merged PRs newest close first, back to `--months`, resuming after the close
    time the last run stopped at (`pr_backfill_closed`, its page in
    `pr_backfill_page`; a finished walk starts over at page 1, its rows rewritten as
    the same versions). Forgejo's API has no merged-date search, so this walk
    replaces GitHub's day windows. `--max-prs` should exceed the number of PRs closed
    in one second, or a resume re-reads that second and makes no progress."""
    from datetime import datetime, timedelta

    from server.clients import forgejo
    from server.clients.github import GitHubError, RateLimited
    from server.code.domain.index.remote import forgejo_api_repo
    from server.code.store.index import CodeRepo
    from server.code.workers.pr_history import pr_rows
    from server.core.ch import get_client
    from server.settings import settings

    api = forgejo_api_repo(cfg.git_remote)
    await connect_code_plane(get_client(), args)
    org, ns = cfg.org, cfg.namespace
    repo = CodeRepo()
    months = args.months or settings.code_pr_backfill_months
    oldest = naive_utc_now() - timedelta(days=30 * months)
    page = int(await repo.get_state(org, ns, "pr_backfill_page") or 1)
    closed = await repo.get_state(org, ns, "pr_backfill_closed")
    before = datetime.fromisoformat(closed) if closed else None
    total = 0
    while total < args.max_prs:
        try:
            prs, nxt, before = await forgejo.merged_prs_back_to(
                api,
                cfg.github_token,
                oldest,
                max_prs=min(200, args.max_prs - total),
                base=cfg.git_branch,
                start_page=page,
                before=before,
                max_pages=5,
            )
        except RateLimited as e:
            print(f"rate limited ({e}); resume later — cursor kept at page {page}", file=sys.stderr)
            return 1
        except GitHubError as e:
            print(f"forgejo error at page {page}: {e}", file=sys.stderr)
            return 1
        if prs:
            rows = await pr_rows(repo, org, ns, prs, repository=cfg.repo)
            await repo.insert_rows("code_pr_history", rows)
            total += len(prs)
        print(f"  from page {page}: {len(prs)} merged PRs (total {total})")
        closed = before.isoformat() if nxt and before else ""
        await repo.set_state(org, ns, "pr_backfill_closed", closed)
        await repo.set_state(org, ns, "pr_backfill_page", str(nxt or 1))
        if not nxt:
            break
        page = nxt
    print(f"backfill-prs: {total} PRs back to {oldest.date()}")
    _note(prs=total)
    return 0


async def _backfill_reviews(args: argparse.Namespace) -> int:
    from server.clients.github import GitHubError, RateLimited, pr_review_comments
    from server.code.app.pr_keep_out import KeepOut
    from server.code.store.index import CodeRepo
    from server.code.store.pr_reviews_rows import review_rows
    from server.core.ch import get_client

    cfg = _repo_cfg(args)
    if cfg.pr_source != "github":
        print("backfill-reviews: GitHub repositories only", file=sys.stderr)
        return 2
    if not cfg.github_token:
        print(
            "backfill-reviews: LOOM_CODE_GITHUB_TOKEN required (one request per PR)",
            file=sys.stderr,
        )
        return 2
    await connect_code_plane(get_client(), args)
    org, ns = cfg.org, cfg.namespace
    repo = CodeRepo()
    rows = await repo._ch.query_all(
        """
        SELECT h.pr_number AS pr_number
        FROM loom.code_pr_history AS h FINAL
        LEFT ANTI JOIN (
            SELECT DISTINCT pr_number FROM loom.code_pr_reviews
            WHERE org = {org:String} AND namespace = {ns:String}
        ) AS r ON r.pr_number = h.pr_number
        WHERE h.org = {org:String} AND h.namespace = {ns:String} AND h.tombstoned_at IS NULL
        ORDER BY h.merged_at DESC
        LIMIT {n:UInt32}
        """,
        {"org": org, "ns": ns, "n": args.prs},
    )
    todo = [int(r["pr_number"]) for r in rows]
    # A kept-out author's comments are stored without their text.
    keep = KeepOut(cfg, _cli_actor())
    fetched = written = empty = 0
    for n in todo:
        try:
            comments = await pr_review_comments(cfg.repo, cfg.github_token, n)
        except RateLimited as e:
            print(f"rate limited ({e}); {fetched} PRs done — rerun later", file=sys.stderr)
            break
        except GitHubError as e:
            print(f"#{n}: {e}", file=sys.stderr)
            continue
        fetched += 1
        # The marker row for an empty fetch is what makes this command
        # resumable: without it every comment-less PR came back "pending".
        fetched_rows = review_rows(org, ns, n, comments)
        await keep.blank("code_pr_reviews", fetched_rows)
        await repo.insert_rows("code_pr_reviews", fetched_rows)
        await keep.audit()
        written += len(comments)
        if not comments:
            empty += 1
    print(
        f"backfill-reviews: {fetched} PRs fetched, {written} comments stored, "
        f"{empty} PRs without inline comments (of {len(todo)} pending)"
    )
    return 0


async def _backfill_items(args: argparse.Namespace) -> int:
    from datetime import datetime, timedelta

    from server.clients.github import GitHubError, RateLimited, github_items_since, items_cursor
    from server.code.app.pr_keep_out import KeepOut
    from server.code.store.index import CodeRepo, build_row
    from server.core.ch import get_client
    from server.settings import settings

    cfg = _repo_cfg(args)
    if cfg.pr_source != "github":
        print("backfill-items: GitHub repositories only", file=sys.stderr)
        return 2
    if not cfg.github_token:
        print("backfill-items: LOOM_CODE_GITHUB_TOKEN required", file=sys.stderr)
        return 2
    await connect_code_plane(get_client(), args)
    org, ns = cfg.org, cfg.namespace
    repo = CodeRepo()
    if args.since:
        since = datetime.fromisoformat(args.since)
    else:
        cur = await repo.get_state(org, ns, "gh_items_cursor")
        since = (
            datetime.fromisoformat(cur)
            if cur
            else naive_utc_now() - timedelta(days=settings.code_gh_items_backfill_days)
        )
    try:
        items = await github_items_since(cfg.repo, cfg.github_token, since, max_pages=args.pages)
    except RateLimited as e:
        print(f"rate limited ({e}); rerun later — cursor unmoved", file=sys.stderr)
        return 1
    except GitHubError as e:
        print(f"backfill-items: {e}", file=sys.stderr)
        return 1
    if not items:
        print("backfill-items: nothing newer than", since.isoformat())
        return 0
    rows = [
        build_row(
            "code_gh_items",
            org=org,
            namespace=ns,
            number=it.number,
            is_pr=it.is_pr,
            state=it.state,
            state_reason=it.state_reason,
            author=it.author,
            title=it.title,
            labels=list(it.labels),
            opened_at=it.opened_at,
            closed_at=it.closed_at,
            merged_at=it.merged_at,
            updated_at=it.updated_at,
        )
        for it in items
    ]
    keep = KeepOut(cfg, _cli_actor())
    await keep.blank("code_gh_items", rows)  # a kept-out author's items are stored without a title
    for i in range(0, len(rows), 1000):
        await repo.insert_rows("code_gh_items", rows[i : i + 1000])
    await keep.audit()
    newest = items_cursor(items) or since
    await repo.set_state(org, ns, "gh_items_cursor", newest.isoformat())
    prs = sum(1 for it in items if it.is_pr)
    print(
        f"backfill-items: {len(items)} items ({prs} PRs, {len(items) - prs} issues) since "
        f"{since.date()} → cursor {newest.isoformat()}; walked up to {args.pages} pages"
    )
    return 0


async def _backfill_assignees(args: argparse.Namespace) -> int:
    from server.clients.github import GitHubError, RateLimited, merged_pr_assignees
    from server.code.store.index import CODE_PR_COLS, CodeRepo, build_row
    from server.core.ch import get_client

    cfg = _repo_cfg(args)
    if cfg.pr_source != "github":
        print("backfill-assignees: GitHub repositories only", file=sys.stderr)
        return 2
    if not cfg.github_token:
        print("backfill-assignees: LOOM_CODE_GITHUB_TOKEN required", file=sys.stderr)
        return 2
    await connect_code_plane(get_client(), args)
    org, ns = cfg.org, cfg.namespace
    repo = CodeRepo()
    try:
        fetched = await merged_pr_assignees(cfg.repo, cfg.github_token, pages=args.pages)
    except RateLimited as e:
        print(f"rate limited ({e}); rerun later", file=sys.stderr)
        return 1
    except GitHubError as e:
        print(f"backfill-assignees: {e}", file=sys.stderr)
        return 1
    with_assignees = {n: a for n, a in fetched.items() if a}
    if not with_assignees:
        print("backfill-assignees: nothing to write")
        return 0
    # Re-emit the stored row with assignees set (ReplacingMergeTree: every
    # column travels, a fresh version wins); rows already carrying the same
    # assignees are left alone so the command is idempotent.
    rows = await repo._ch.query_all(
        """
        SELECT * FROM loom.code_pr_history FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND pr_number IN {nums:Array(UInt32)} AND tombstoned_at IS NULL
        """,
        {"org": org, "ns": ns, "nums": list(with_assignees)},
    )
    out = []
    for r in rows:
        want = with_assignees[int(r["pr_number"])]
        if [str(a) for a in (r.get("assignees") or [])] == want:
            continue
        clean = {}
        for k, v in r.items():
            if k not in CODE_PR_COLS or k == "version":
                continue
            clean[k] = v.decode("utf-8", "ignore").rstrip("\x00") if isinstance(v, bytes) else v
        clean["assignees"] = want
        out.append(build_row("code_pr_history", **clean))
    for i in range(0, len(out), 500):
        await repo.insert_rows("code_pr_history", out[i : i + 500])
    print(
        f"backfill-assignees: {len(fetched)} merged PRs listed, {len(with_assignees)} with "
        f"assignees, {len(rows)} stored here, {len(out)} rows updated"
    )
    return 0
