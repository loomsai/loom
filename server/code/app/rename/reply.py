"""One page of a rename plan as the reply: the lists on page 1, the files whose diffs fit
the page's token and character budgets, each rendered from its blob at `as_of`, and one
next step per cause.

Every page of every transport stays within the reply's character budget
(`units.reply_max_chars`): the files' budget is what the page's reply without files
leaves, and a single file over it is listed with an empty diff (`diff_over_reply_size`)."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from server.code.api.models_rename import (
    CodeRenamePlanOutput,
    RenameCandidate,
    RenameFile,
    RenameTarget,
    RenameUnresolved,
)
from server.code.app.index import gitrepo
from server.code.app.index.mirrors import history_dir
from server.code.app.rename import parse_pool
from server.code.app.rename.build import mirror_in_time
from server.code.app.spans import code_span, span_attrs
from server.code.domain import declaration
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.rename import assemble, causes, patch
from server.code.domain.rename.limits import MAX_READ_BYTES
from server.code.domain.rename.plan import FilePlan, Plan
from server.code.domain.units import estimate_json_tokens, reply_chars, reply_max_chars
from server.core.errors import OverloadedError, ValidationError

logger = logging.getLogger(__name__)

_COMMIT = re.compile(r"[0-9a-f]{40}")
# The reply causes a page may add once its files are known, counted in its skeleton
_PAGE_CAUSES = ("crlf_file", "diff_over_reply_size")


@dataclass(frozen=True, slots=True)
class Page:
    out: CodeRenamePlanOutput
    paths: list[str]  # the page's files
    tokens: int  # what the reply costs the agent


@dataclass(frozen=True, slots=True)
class Ask:
    """What one call asks of a plan."""

    org: str
    ns: str
    include_mentions: bool
    offset: int
    patch: bool  # format="patch": every file, no paging
    trace_run_id: str


async def reply(plan: Plan, ask: Ask, blobs: Mapping[str, bytes]) -> Page:
    """The page of `plan` at `ask.offset`, or every file when `ask.patch`. `blobs` holds
    old contents a fresh build still has, by blob id; the rest are read from the mirror.
    ValidationError for an offset past the plan's files; OverloadedError when a page's
    blob is missing or does not give the plan's new blob."""
    files = plan.files
    if ask.patch:
        # one reply of every file: offset pages the json form only
        ask = replace(ask, offset=0)
    if ask.offset > len(files):
        raise ValidationError(f"offset: beyond the plan's {len(files)} files")
    base = list(plan.causes)
    if not ask.include_mentions and plan.mentions_count:
        base.append("mentions_unlisted")
    if ask.patch:
        end, next_offset, over = len(files), None, False
    else:
        end, next_offset, over = _cut(plan, ask, base)
    shown = files[ask.offset : end]
    texts: list[str] = []
    crlf = False
    if shown and not over:
        with code_span("rename.diff") as span:
            old = _contents(shown, blobs)
            got = await _read(shown, old, ask)
            texts = await _render(shown, got, plan)
            crlf = any(b"\r\n" in got[f.old_blob] for f in shown)
            span_attrs(span, files=len(shown), tokens=sum(f.diff_tokens for f in shown))
    page_causes = [
        *base,
        *(["crlf_file"] if crlf else []),
        *(["diff_over_reply_size"] if over else []),
    ]
    out = _out(plan, ask, page_causes, shown, "".join(texts), next_offset)
    return Page(out, [f.path for f in shown], estimate_json_tokens(out.model_dump(mode="json")))


def _cut(plan: Plan, ask: Ask, base: list[str]) -> tuple[int, int | None, bool]:
    """(end, next_offset, whether the page's one file is over the character budget)."""
    files = plan.files
    skeleton = _out(plan, ask, [*base, *_PAGE_CAUSES], (), "", len(files))
    char_budget = reply_max_chars() - reply_chars(skeleton.model_dump(mode="json"))
    lists: list[Any] = []
    if ask.offset == 0:
        lists = [*skeleton.unresolved, *skeleton.mentions, *skeleton.candidates]
    budget = patch.page_tokens(
        ask.offset,
        estimate_json_tokens([v if isinstance(v, str) else v.model_dump() for v in lists]),
    )
    end, next_offset = patch.page(
        [f.diff_tokens for f in files],
        [f.diff_chars for f in files],
        ask.offset,
        budget,
        char_budget,
    )
    over = end == ask.offset + 1 and files[ask.offset].diff_chars > char_budget
    return end, next_offset, over


def _contents(shown: Sequence[FilePlan], blobs: Mapping[str, bytes]) -> dict[str, bytes]:
    return {f.old_blob: blobs[f.old_blob] for f in shown if f.old_blob in blobs}


async def _read(shown: Sequence[FilePlan], have: dict[str, bytes], ask: Ask) -> dict[str, bytes]:
    """The page's old contents: `have`, then the mirror for the rest."""
    want = [f.old_blob for f in shown if f.old_blob not in have]
    if not want:
        return have
    git_dir, _why = await history_dir(repo_for_namespace(ask.org, ask.ns), clone=False)
    if not git_dir:
        raise OverloadedError("this host's mirror is not ready; retry shortly")
    with mirror_in_time():
        # a plan's files were read within MAX_READ_BYTES when it was built
        got = await gitrepo.read_blobs(
            git_dir, want, max_bytes_each=MAX_READ_BYTES, max_total=MAX_READ_BYTES
        )
    return {**have, **{oid: data for oid, data in got.items() if data is not None}}


async def _render(shown: Sequence[FilePlan], got: dict[str, bytes], plan: Plan) -> list[str]:
    assert plan.target is not None  # a plan with files has a target
    try:
        return await parse_pool.run(assemble.render_page, shown, got, plan.target.old_name)
    except ValueError as e:
        logger.warning("rename plan %s at %s: %s", plan.plan_id, plan.as_of, e)
        raise OverloadedError("a rename plan's blob did not match; retry shortly") from None


def _out(
    plan: Plan,
    ask: Ask,
    page_causes: list[str],
    shown: Sequence[FilePlan],
    diff: str,
    next_offset: int | None,
) -> CodeRenamePlanOutput:
    t = plan.target
    first = ask.offset == 0
    lang = (declaration.grammar_for(t.site.rpartition(":")[0]) or "") if t else ""
    return CodeRenamePlanOutput(
        verdict=plan.verdict,  # type: ignore[arg-type]  # a VERDICTS member
        epistemic="exact" if plan.verdict == "complete" else "lower_bound",
        causes=list(dict.fromkeys(page_causes)),
        next_steps=causes.next_steps(page_causes, new=t.new_name if t else "", lang=lang),
        as_of=plan.as_of,
        target=None if t is None else RenameTarget.model_validate(t, from_attributes=True),
        files_count=len(plan.files),
        edits_count=plan.edits_count,
        unresolved_count=plan.unresolved_count,
        mentions_count=plan.mentions_count,
        unresolved=[RenameUnresolved(site=s, cause=c) for s, c in plan.unresolved] if first else [],
        mentions=list(plan.mentions) if first and ask.include_mentions else [],
        candidates=[
            RenameCandidate(symbol_id=i, site=s, qualified_name=q, kind=k)
            for i, s, q, k in plan.candidates
        ],
        files=[
            RenameFile(path=f.path, old_blob=f.old_blob, new_blob=f.new_blob, edits=len(f.edits))
            for f in shown
        ],
        diff=diff,
        next_offset=next_offset,
        plan_id=plan.plan_id,
        trace_run_id=ask.trace_run_id,
        patch_command=patch.patch_command(ask.org, ask.ns, t)
        if t and plan.files and plan.verdict in causes.DIFF_VERDICTS
        else "",
        local_check=patch.local_check(plan.as_of, t.old_name)
        if t and _COMMIT.fullmatch(plan.as_of)
        else "",
    )
