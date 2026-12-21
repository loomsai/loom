"""The PRs, issues and branches a memory's text names, and whether one makes the memory
out of date (docs/architecture/memory-architecture.md, "Memories made stale by an event").

The link worker extracts a memory's refs (`extract`) into loom.memory_event_refs. A read
joins each cued ref to the PR-history mirror: a number to its item's rows (`item_state`),
a branch to the newest merged PR opened from it (`branch_state`). It asks `marks` whether
that item merged or closed after the memory's text was written. A ref is cued when the
in-flight wording around it ("until #12 lands", "PR #12 is not merged yet", "in progress
on branch feat/x") says the memory was written while the item was open. Pure: no I/O.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar, Literal

from pydantic import BaseModel

from server.core.datetimes import as_aware_utc
from server.core.hashing import hash_text
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.domain.trust import CONFIRMED_STATES, verification_state

# Raise on any change to the patterns below: the worker extracts every memory again.
CUE_VERSION = 3
# The cue classes a read honours: a ref whose cue a later build dropped never marks.
# "waiting on", "blocked by", "still open" and "TODO" cue nothing: in a memory they more
# often record history or name something else (a setting, a mechanism) than say that the
# item is still open.
CUE_CLASSES = frozenset({"until", "in_progress", "not_merged", "draft"})
# Classes that count only near the number: "keep it until #12 lands, see #9" holds until
# #12 alone.
NEAR_CUES = frozenset({"until"})
# Refs kept of one memory, as a memory keeps at most 32 code links.
# not a setting: reads limit their rows by it, so lowering it can hide stored refs
MAX_REFS = 32
# The characters of a memory's text read for refs: bounds the work on a huge value.
_MAX_CHARS = 20_000  # not a setting: part of the extraction, so a change raises CUE_VERSION

EventKind = Literal["pr", "issue", "branch"]
EventState = Literal["merged", "closed"]
# A served revision's event freshness in its use guidance: `closed` when an event makes it
# out of date (`marks`).
EventFreshness = Literal["closed", "not_applicable"]


class EventFlag(BaseModel):
    """The event that makes a served memory out of date."""

    ref: str  # "#4127" for a number, the branch name for a branch
    kind: EventKind
    state: EventState
    state_reason: str = ""  # GitHub's: "completed" | "not_planned" | ""; never "duplicate"
    at: datetime  # when the item merged or closed, UTC
    title: str = ""  # the item's title as the mirror holds it; "" when not mirrored
    cue: str  # the cue class
    pr: int = 0  # for a branch: the PR that merged it; 0 otherwise
    # the served row's writer when it is not the caller's, on a server with sign-in
    # ("unknown" when the row names none); "" for the caller's own row and on every
    # server without sign-in
    writer: str = ""


class EventRef(BaseModel):
    """One ref of a memory as memory.get serves it."""

    ref: str  # the same form as EventFlag.ref
    kind: Literal["unknown", "pr", "issue", "branch"]
    state: Literal["unknown", "open", "merged", "closed"]
    state_reason: str = ""
    at: datetime | None = None  # when the item merged or closed
    cue: str = ""
    marks: bool = False  # this ref makes the memory out of date now
    pr: int = 0  # for a branch: the PR that merged it; 0 otherwise


@dataclass(frozen=True)
class Found:
    """A ref `extract` found in a memory's text."""

    ref: str  # a number as digits without leading zeros, or a branch name
    cue: str  # the cue class, or "" when the text names the item without in-flight wording
    url_repo: str = ""  # "https://host/owner/name" when a full URL named it, else ""


@dataclass(frozen=True)
class ItemState:
    """What the PR-history mirror holds of one item."""

    kind: str  # "unknown" | "pr" | "issue" | "branch"
    state: str  # "unknown" | "open" | "merged" | "closed"
    state_reason: str = ""
    opened_at: datetime | None = None  # UTC; None when the mirror does not know it
    event_at: datetime | None = None  # when it merged or closed, UTC
    title: str = ""
    pr: int = 0  # for a branch: the PR that merged it
    UNKNOWN: ClassVar[ItemState]


ItemState.UNKNOWN = ItemState("unknown", "unknown")


# --- extraction ------------------------------------------------------------------------

_SENTENCES = re.compile(r"(?<=[.!?;])\s+|\n+")
# "#4127", "PR #4127", "PR#4127", "PR 4127", "pull request #4127", "issue#12";
# not "&#123;", "page#12", "#12abc"
_NUMBER = re.compile(r"(?:(?<![\w/&#])#|\b(?:PR|pull request|issue)\s*#?)(\d{1,7})\b", re.I)
_URL = re.compile(
    r"https?://([A-Za-z0-9.-]+(?::\d+)?)/([\w.-]+)/([\w.-]+)/(?:pull|pulls|issues)/(\d{1,7})\b"
)
# A ref takes the first class in this order whose wording its sentence holds.
_CUES = tuple(
    (cue, re.compile(pattern, re.I))
    for cue, pattern in (
        (
            "until",
            r"\buntil\b|\btill\b"
            r"|\bonce\b[^.;!?]{0,40}\b(?:lands?|merges?|ships?|closes?"
            r"|is (?:merged|fixed|closed|resolved))\b"
            r"|\bafter\b[^.;!?]{0,40}\b(?:lands?|merges?|is merged)\b",
        ),
        (
            "in_progress",
            r"\bin[ -]progress\b|\bwip\b|\bwork in progress\b|\bongoing\b|\bunderway\b"
            r"|\bbeing worked on\b|\bin[ -]flight\b",
        ),
        (
            "not_merged",
            r"\bnot (?:yet )?(?:merged|landed|shipped)\b|\bunmerged\b"
            r"|\b(?:hasn't|has not|haven't|have not) (?:merged|landed)\b|\byet to (?:merge|land)\b",
        ),
        ("draft", r"\bdraft\b"),
    )
)
_DONE = r"(?:merged|landed|fixed|closed|resolved|shipped|done|completed|reverted)"
# A full URL (groups 1-4, as `_URL`) or a number (group 5).
_REF = rf"(?:{_URL.pattern}|(?:#|\b(?:PR|pull request|issue)\s*#?)(\d{{1,7}})\b)"
# A ref cited as done: "fixed in #12", then "#12 was merged".
_CITED = (
    re.compile(rf"(?<!not )(?<!n't ){_DONE}\s+(?:in|by|via|with)\s+{_REF}", re.I),
    re.compile(rf"{_REF}\s+(?:was |has been |has |got )?{_DONE}\b", re.I),
)
_CONDITION = re.compile(r"\b(?:until|till|once|after|when|unless|before|if)\b", re.I)
# Where `_cited` splits a sentence into clauses; a URL's colon ("https://", ":8443") splits
# none.
_CLAUSE = re.compile(r"[,;(—]|:(?!//|\d)")
# A clause break; a comma before another ref keeps a list together ("until #12, #13 land"),
# and a URL's colon ("https://", ":8443") is none.
_BREAK = re.compile(r"[;(—]|:(?!//|\d)|,(?!\s*(?:and\b|or\b|#|PR\b|pull request\b|issue\b))", re.I)
# Words between a near cue and its number.
_NEAR_WORDS = 6
# A branch a sentence names: "branch feat/x", "Branch: feat/x", "the `feat/x` branch",
# "the feat/x branch", "on feat/x". A name starts with a word character, as a git
# branch's does, never `-`, `/` or `.`: "on -n" and "on ./x" name none. The two forms
# without quotes or the word "branch" before the name take only a name with a `/`, so
# prose such as "on read-only", "on user_id" or "the long-lived branch" names none.
_BRANCHES = tuple(
    re.compile(pattern, re.I)
    for pattern in (
        r"\bbranch:?\s+[`'\"]?(\w[\w./-]*)",
        r"`(\w[\w./-]*)`\s+branch\b",
        # no name character before the name, so each word is tried once: the work stays
        # linear on a long dashed token
        r"(?<![\w./-])(\w[\w.-]*/[\w./-]*)\s+branch\b",
        r"\bon\s+[`'\"]?(\w[\w.-]*/[\w./-]*)",
    )
)
_FILE_EXTENSION = re.compile(r"\.[A-Za-z]\w{0,5}$")
# The longest branch name kept: the mirror cuts a PR's `head_ref` at 200 characters.
_MAX_BRANCH_CHARS = 200  # not a setting: it follows the mirror's cut


def extract(text: str, *, near_cues: frozenset[str] = NEAR_CUES) -> list[Found]:
    """The PRs, issues and branches `text` names, each once, with the cue class of its
    in-flight wording. A cued occurrence of an item wins over an uncued one; at most `MAX_REFS`.
    An occurrence that cannot change the answer (its item already cued, or a new item
    once `MAX_REFS` are found) is passed over, so the work stays linear in the text."""
    found: dict[tuple[str, str], Found] = {}
    for sentence in _SENTENCES.split(text[:_MAX_CHARS]):
        refs = _refs_in(sentence)
        if not refs:
            continue
        cues = [(cue, ms) for cue, pattern in _CUES if (ms := list(pattern.finditer(sentence)))]
        cited = _cited(sentence) if cues else set()
        for m, ref, url_repo in refs:
            earlier = found.get((url_repo, ref))
            if earlier is not None and earlier.cue:
                continue  # a cued occurrence already won
            if earlier is None and len(found) >= MAX_REFS:
                continue
            cue = "" if (url_repo, ref) in cited else _cue_of(sentence, m, cues, near_cues)
            found[(url_repo, ref)] = Found(ref, cue, url_repo)
    return list(found.values())


def _refs_in(sentence: str) -> list[tuple[re.Match[str], str, str]]:
    """Each ref of `sentence` in order: its match, the ref (a number's digits without
    leading zeros, or a branch name) and, for a full URL, the repository it names. A
    number inside a URL is the URL's."""
    urls = list(_URL.finditer(sentence))
    numbers = [(m, m[4], _repo_of(m)) for m in urls]
    numbers += [
        (m, m[1], "")
        for m in _NUMBER.finditer(sentence)
        if not any(u.start() <= m.start() < u.end() for u in urls)
    ]
    refs = [(m, digits.lstrip("0"), repo) for m, digits, repo in numbers if digits.lstrip("0")]
    refs += [
        (m, name, "")
        for pattern in _BRANCHES
        for m in pattern.finditer(sentence)
        if (name := _branch_name(m[1]))
    ]
    return sorted(refs, key=lambda r: r[0].start())


def _branch_name(raw: str) -> str:
    """The branch `raw` names, or "" when it names no work in flight. A remote's
    `origin/` is dropped, and a sentence's closing dots are not part of the name."""
    name = raw.rstrip(".").removeprefix("origin/")
    if len(name) > _MAX_BRANCH_CHARS or name.lower().startswith("release"):
        return ""  # longer than the mirror keeps, or a long-lived release line
    if name.endswith("/") or _FILE_EXTENSION.search(name):
        return ""  # a path
    if not any(c in name for c in "/-_") or not any(c.isalpha() for c in name):
        return ""  # a plain word (main, master, trunk, develop), a number or a date
    return name


def _repo_of(url: re.Match[str]) -> str:
    """The repository a full URL's match (`_URL`, or `_REF`'s URL groups) names."""
    return f"https://{url[1]}/{url[2]}/{url[3]}"


def _cue_of(
    sentence: str,
    ref: re.Match[str],
    cues: list[tuple[str, list[re.Match[str]]]],
    near_cues: frozenset[str],
) -> str:
    """The first of the sentence's cue classes that applies to `ref`: one of `near_cues`
    only when one of its matches is near it."""
    return next(
        (
            cue
            for cue, ms in cues
            if cue not in near_cues or any(_near(sentence, m, ref) for m in _beside(ms, ref))
        ),
        "",
    )


def _beside(ms: list[re.Match[str]], ref: re.Match[str]) -> list[re.Match[str]]:
    """The matches of `ms` (in order, not overlapping) nearest `ref` on each side: when
    any of `ms` is near `ref`, one of these is, so the work stays linear."""
    i = bisect_left(ms, ref.start(), key=lambda m: m.start())
    return ms[max(i - 1, 0) : i + 1]


def _cited(sentence: str) -> set[tuple[str, str]]:
    """The refs `sentence` cites as already done, as (repository of a full URL or "",
    number): "fixed in #12", "#12 was merged", "#12 has been merged". Never with "is" or
    "to be" ("blocked until #12 is fixed", "waiting for #12 to be merged"), and never
    after a condition opened in the same clause ("once #12 has merged, re-enable the
    gate")."""
    cited: set[tuple[str, str]] = set()
    for clause in _CLAUSE.split(sentence):
        condition = _CONDITION.search(clause)
        for pattern in _CITED:
            for m in pattern.finditer(clause):
                if condition is None or condition.start() > m.start():
                    url_repo = _repo_of(m) if m[1] else ""
                    cited.add((url_repo, (m[4] or m[5]).lstrip("0")))
    return cited


def _near(sentence: str, a: re.Match[str], b: re.Match[str]) -> bool:
    """A cue and a ref, in either order, at most 6 words apart with no clause break
    between them. The break is looked for up to the second one's end, so a comma right
    before the second one sees what follows it."""
    lo, hi = sorted((a, b), key=lambda m: m.start())
    if len(sentence[lo.end() : hi.start()].split(maxsplit=_NEAR_WORDS)) > _NEAR_WORDS:
        return False
    brk = _BREAK.search(sentence, lo.end(), hi.end())
    return brk is None or brk.start() >= hi.start()


# --- item state and the mark -----------------------------------------------------------


def item_state(rows: Sequence[Mapping[str, Any]]) -> ItemState:
    """The state of one item from its mirror rows: `src` "gh" (loom.code_gh_items, any
    state) or "pr" (loom.code_pr_history, merged PRs). A merge is final, so it wins over
    a stale `open` row; a reopened issue reads open."""
    gh = next((r for r in rows if r["src"] == "gh"), None)
    pr = next((r for r in rows if r["src"] == "pr"), None)
    opened = _known(gh["opened_at"]) if gh else (_known(pr["opened_at"]) if pr else None)
    title = str(gh["title"] or "") if gh else ""
    title = title or (str(pr["title"] or "") if pr else "")
    if gh and gh["is_pr"] and _known(gh["merged_at"]):
        return ItemState("pr", "merged", "", opened, _known(gh["merged_at"]), title)
    if pr:
        return ItemState("pr", "merged", "", opened, _known(pr["merged_at"]), title)
    if gh:
        kind = "pr" if gh["is_pr"] else "issue"
        reason = str(gh["state_reason"] or "")
        if gh["state"] == "closed":
            return ItemState(kind, "closed", reason, opened, _known(gh["closed_at"]), title)
        return ItemState(kind, "open", reason, opened, None, title)
    return ItemState.UNKNOWN


def branch_state(row: Mapping[str, Any] | None) -> ItemState:
    """The state of one branch from its `branch_states` row (the newest merged PR opened
    from it): merged, in that PR; unknown when no merged PR came from it."""
    if row is None:
        return ItemState.UNKNOWN
    return ItemState("branch", "merged", event_at=_known(row["last_merged_at"]), pr=int(row["pr"]))


def _known(value: Any) -> datetime | None:
    """A mirror time as aware UTC; None when unset (NULL, or the epoch an old anonymous
    PR row holds)."""
    at = as_aware_utc(value)
    return at if at is not None and at.timestamp() > 0 else None


def closed_after_write(ref: Mapping[str, Any], item: ItemState) -> bool:
    """The clauses of the mark that need no memory head: the item merged or closed (not
    as a duplicate), was opened before the memory's text was written, and its event came
    after. A number whose opening is unknown never counts."""
    if item.state not in ("merged", "closed") or item.event_at is None:
        return False
    if item.state_reason == "duplicate":
        return False
    written: datetime | None = as_aware_utc(ref["written_at"])
    if written is None:
        return False
    if item.kind != "branch" and (item.opened_at is None or item.opened_at > written):
        return False
    return item.event_at > written


def marks(
    ref: Mapping[str, Any], item: ItemState, head: Mapping[str, Any], inputs_now: str
) -> bool:
    """Whether `ref` makes the memory `head` out of date now: a cued ref of a repository
    indexed here, made from the memory's current inputs (`inputs_now`), whose item
    merged or closed after the text was written, on a served head that no attestation
    dated at or after the event covers. `head` is a served row (with `content_sha256`)
    or a link worker head (with `sha`)."""
    if ref["cue"] not in CUE_CLASSES:
        return False
    if str(ref["code_namespace"]).startswith("repo:"):
        return False  # a memory of a repository not indexed here: coverage only
    if ref["inputs_hash"] != inputs_now:
        return False  # made from older text
    if not closed_after_write(ref, item):
        return False
    if head["status"] not in SERVED_STATUSES or head.get("tombstoned_at") is not None:
        return False
    return not _attested_since(head, item.event_at)


def _attested_since(head: Mapping[str, Any], at: datetime | None) -> bool:
    """A current attestation of the head's text (a person's or a service account's),
    dated at or after `at`."""
    sha = hash_text(head.get("content_sha256") or head.get("sha"))
    state = verification_state(head.get("verified_by"), head.get("verified_sha256"), sha)
    verified_at = as_aware_utc(head.get("verified_at"))
    return (
        state in CONFIRMED_STATES
        and verified_at is not None
        and at is not None
        and verified_at >= at
    )


# --- what a read serves ----------------------------------------------------------------


def _ref_text(ref: str) -> str:
    """A number as `#4127`; a branch name as it is."""
    return f"#{ref}" if ref.isdigit() else ref


def to_flag(ref: Mapping[str, Any], item: ItemState, *, writer: str = "") -> EventFlag:
    """The flag of a ref that marks (`marks`)."""
    return EventFlag(
        ref=_ref_text(str(ref["ref"])),
        kind=item.kind,  # type: ignore[arg-type]  # a marking item is a pr, issue or branch
        state=item.state,  # type: ignore[arg-type]  # and merged or closed
        state_reason=item.state_reason,
        at=item.event_at,  # type: ignore[arg-type]  # set on every merged or closed item
        title=item.title,
        cue=str(ref["cue"]),
        pr=item.pr,
        writer=writer,
    )


def to_event_ref(ref: Mapping[str, Any], item: ItemState, *, marked: bool) -> EventRef:
    """One ref with its item's state, as memory.get serves it."""
    return EventRef(
        ref=_ref_text(str(ref["ref"])),
        kind=item.kind,  # type: ignore[arg-type]  # one of ItemState's kinds
        state=item.state,  # type: ignore[arg-type]  # one of ItemState's states
        state_reason=item.state_reason,
        at=item.event_at,
        cue=str(ref["cue"]),
        marks=marked,
        pr=item.pr,
    )


def phrase(flag: EventFlag | Mapping[str, Any]) -> str:
    """What happened, as the label `(out of date: <phrase>)` prints it: "PR #4127 merged
    2026-12-09". Takes a flag or its dump (a JSON dump holds `at` as text)."""
    f = flag if isinstance(flag, EventFlag) else EventFlag.model_validate(flag)
    day = as_aware_utc(f.at).astimezone(UTC).date().isoformat()
    if f.kind == "branch":
        return f"branch {f.ref} merged in PR #{f.pr} {day}"
    if f.kind == "issue":
        how = "closed as not planned" if f.state_reason == "not_planned" else "closed"
        return f"issue {f.ref} {how} {day}"
    how = "merged" if f.state == "merged" else "closed without merging"
    return f"PR {f.ref} {how} {day}"


# A slot line fits the session-start section's line budget (32 tokens of 4 characters),
# and its excerpt keeps at least this many characters, the key giving way first.
_SLOT_LINE_CHARS = 128
_SLOT_EXCERPT_MIN = 24
_SLOT_TEXT_CHARS = 200


def slot_line(memory_key: str, text: str, flag: EventFlag) -> str:
    """The session-start line of an out-of-date memory, at most 128 characters:
    `Out of date: <key> "<excerpt>" — <phrase>.`. `text` is the memory's text, decoded."""
    lead, tail = "Out of date: ", f" — {phrase(flag)}."
    fixed = len(lead) + len(' ""') + len(tail)
    room = _SLOT_LINE_CHARS - fixed - len(memory_key)
    if room < _SLOT_EXCERPT_MIN:
        memory_key = _cut(memory_key, _SLOT_LINE_CHARS - fixed - _SLOT_EXCERPT_MIN)
        room = _SLOT_EXCERPT_MIN
    excerpt = _cut(" ".join(text[:_SLOT_TEXT_CHARS].split()), room)
    return f'{lead}{memory_key} "{excerpt}"{tail}'


def _cut(text: str, width: int) -> str:
    """`text` in at most `width` characters (at least one), ending in `…` when cut."""
    width = max(width, 1)
    return text if len(text) <= width else text[: width - 1] + "…"


def instruction(single_user: bool, n: int, *, verify: bool) -> str:
    """The line under the session-start lines of `n` out-of-date memories: when to ask the
    user about them, once, and how to keep one. On a server without sign-in
    (`single_user`) an MCP call carries no token, so the keep names the actor the one
    user's agent writes as; with sign-in the token decides and the keep names none.
    Without `verify` it names no keep operation: that is the line of a request narrowed
    to one user or session (a token narrowed that way is refused `memory.verify`), and
    the request's scope decides for every form."""
    them, each = ("it", "it") if n == 1 else ("these", "each")
    actor = 'actor "process:you" and ' if single_user else ""
    keep = (
        f" (keep: loom_op memory.verify with {actor}the memory_id "
        "and content_sha256 from loom_memory_get)"
        if verify
        else ""
    )
    return (
        f"Before relying on {them}, or at the end of the task, ask the user once whether to "
        f"update, delete or keep {each}{keep}; change nothing without an answer."
    )
