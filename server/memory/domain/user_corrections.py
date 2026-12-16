"""User corrections: the turns of a coding session where the user tells the agent it was
wrong and what to do instead. A model call of their own reports them (`PROMPT`); this
module picks the turns and the served memories that call is shown, checks what it
reported and names the rows. Pure: no I/O.

docs/features/memory/user-corrections.md describes the whole path."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Final

from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.memory.domain.fact_scope import PERSON_PREFIX, person_tag
from server.memory.domain.prompt_fence import FENCE_NOTE

# The number of schemas/migrations/216_memory_user_corrections.sql: no row is written, and
# `namespace.register` takes no `user_corrections`, until every live replica runs it.
MIGRATION: Final = 216
# The version of a row a capture writes; a rewrite (dismiss, decision) takes `time_ns()`,
# so a replayed capture never revives a row a person dismissed.
CAPTURE_VERSION: Final = 1
# The `dismissed_by` of a correction row a later examination of its turn did not report,
# written again at `CAPTURE_VERSION`: it counts nowhere and is not listed, and a capture
# that reports the turn again replaces it.
REEXAMINED_BY: Final = "process:user_corrections"
# The most corrections one reply is read for: one window holds a few at most.
MAX_ITEMS: Final = 10  # not a setting: REPLY_TOKENS is sized for this many items
# The corrections call's output budget: MAX_ITEMS items of about 60 tokens each.
REPLY_TOKENS: Final = 1024
# The end of the assistant turn a user turn answers, as the corrections call is shown it.
CONTEXT_CHARS: Final = 800
# `claim` and `instruction` are one line of model text each, clipped to this.
TEXT_CHARS: Final = 80
# The turn's text an event keeps for its author (only while the namespace records).
EXCERPT_CHARS: Final = 400
# The served memories the corrections call is shown beside the nearest rows, and the keys
# read per source (the plugin's stash, the run's read receipts).
SERVED_HEADS: Final = 8
SERVED_READ: Final = 32
SUBJECT_RE: Final = re.compile(r"^[a-z0-9_]{3,80}$")
# A plugin switch turn ("loom: off-record") is an instruction to Loom, never a correction.
SWITCH_PREFIX: Final = "loom:"
OFFER_PREFIX: Final = "uc_"
# The `loom.memory.drops` stage of a reported correction that does not hold, or of text
# blanked out of one.
DROP_STAGE: Final = "user_corrections"
# The tag and key prefix of a memory an accepted offer wrote.
TAG: Final = "user-correction"
KEY_PREFIX: Final = "user_correction_"
# An offer's goal of a session (the session run's goal) is clipped to this.
GOAL_CHARS: Final = 80

_WORD_RE = re.compile(r"[a-z0-9]+")

# The corrections call's system prompt. The fact call never sees it: its prompt and input
# are the same whether or not a capture counts user corrections.
PROMPT: Final = f"""\
USER CORRECTIONS IN A CODING SESSION

You read the user turns of a session between a user and an AI coding assistant. Each
turn under user_turns is shown after the end of the assistant turn it answers, under
its index in the session. List the user corrections among them.

A user correction is a user turn that says something the assistant said, did or
suggested was wrong and says, or plainly implies, what is right ("no, use pnpm, not
npm", "actually the API is v2"). Turning down an idea the assistant suggested, in the
turn shown or earlier, and naming what to do instead is one, even after the user first
went along with it. The turn itself must say or plainly imply that the assistant was
wrong; that it asks for something else is not enough. Not a correction:
- a bare refusal of a suggestion, which states nothing to remember ("no", "skip that",
  "not now");
- a new request, or an instruction or rule the assistant had no way to know before,
  even when the assistant then redoes its work to follow it ("run the tests first",
  "from now on, add a changelog line to every change");
- the user changing or widening an instruction of their own, which the assistant
  followed ("actually, keep that for every session, not just today");
- a correction of anyone but the assistant.
List a correction even when an existing memory already states what is right.

existing_memories, when shown, are stored memories, each under an integer index. An
item names by index the one the correction says is wrong and one that already states
what is right.

Answer with one JSON object and nothing else: {{"user_corrections": [...]}}, at most
one item per user turn, and {{"user_corrections": []}} when no turn corrects the
assistant. An item:
{{"turn": 3, "subject": "package_manager", "claim": "install with npm",
 "instruction": "use pnpm, not npm", "contradicts": null, "stated_by": null}}
- "turn": the user turn's index, as shown
- "subject": snake_case name of what was wrong, as a memory key names it
- "claim": what was wrong, at most 12 words
- "instruction": what is right, at most 12 words
- "contradicts": index of the existing memory the turn says is wrong, else null
- "stated_by": index of an existing memory that already states the instruction, else null

{FENCE_NOTE}
"""


@dataclass(frozen=True)
class Correction:
    """One reported correction that passed `validate`: the turn's index in the capture's
    messages, the subject, what was wrong and what to do instead (clipped), the memory it
    says is wrong (key and stored hash, '' for none) and the memory already stating the
    instruction ('' for none)."""

    turn: int
    subject: str
    claim: str
    instruction: str
    memory_key: str = ""
    memory_sha256: str = ""
    stated_key: str = ""


def is_switch_turn(content: Any) -> bool:
    return str(content or "").lstrip().lower().startswith(SWITCH_PREFIX)


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())[:TEXT_CHARS]


def _index(value: Any, size: int) -> int | None:
    """A list index the model wrote, None for anything else (a bool is no index)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value < size else None


def answered_turns(
    msgs: Sequence[Mapping[str, Any]], last_messages: Sequence[Mapping[str, Any]]
) -> list[tuple[int, str]]:
    """The user turns of `msgs` a correction can be, each with the end of the assistant turn
    it answers (its last `CONTEXT_CHARS` characters, after "…" when cut): a user turn after
    an assistant turn (the last of `last_messages` for turn 0), neither empty nor a switch
    turn."""
    out: list[tuple[int, str]] = []
    for i, m in enumerate(msgs):
        before = msgs[i - 1] if i else (last_messages[-1] if last_messages else None)
        said = str(m.get("content") or "").strip()
        if (
            m.get("role") == "user"
            and said
            and not is_switch_turn(said)
            and before is not None
            and before.get("role") == "assistant"
        ):
            told = str(before.get("content") or "").strip()
            out.append((i, told if len(told) <= CONTEXT_CHARS else "…" + told[-CONTEXT_CHARS:]))
    return out


def validate(
    items: Sequence[Mapping[str, Any]],
    msgs: Sequence[Mapping[str, Any]],
    last_messages: Sequence[Mapping[str, Any]],
    existing: Sequence[Mapping[str, Any]],
) -> tuple[list[Correction], Counter[str]]:
    """The reported corrections that hold among the first `MAX_ITEMS` items, and the drops
    by reason. An item holds when its `turn` is a user turn of `msgs`, not empty, that
    answers an assistant turn (the last of `last_messages` for turn 0), is no switch turn,
    and names a subject and an instruction; one item per turn, the first. These are the
    turns `answered_turns` shows the call, each of which gets a `turn` row. `contradicts`
    and `stated_by` index `existing`, the list the corrections call was shown (an index out
    of range names nothing)."""
    kept: list[Correction] = []
    drops: Counter[str] = Counter()
    seen: set[int] = set()
    for item in items[:MAX_ITEMS]:
        turn = _index(item.get("turn"), len(msgs))
        before = msgs[turn - 1] if turn else (last_messages[-1] if last_messages else None)
        # Stray underscores dropped, so `package__manager_` groups with `package_manager`.
        said = str(item.get("subject") or "").strip().lower()
        subject = "_".join(w for w in said.split("_") if w)
        instruction = _one_line(item.get("instruction"))
        if (
            turn is None
            or msgs[turn].get("role") != "user"
            or not str(msgs[turn].get("content") or "").strip()
        ):
            drops["turn"] += 1
        elif before is None or before.get("role") != "assistant":
            drops["no_assistant_turn"] += 1
        elif is_switch_turn(msgs[turn].get("content")):
            drops["switch_turn"] += 1
        elif not SUBJECT_RE.match(subject):
            drops["subject"] += 1
        elif not instruction:
            drops["instruction"] += 1
        elif turn in seen:
            drops["second_item"] += 1
        else:
            seen.add(turn)
            wrong = _named(existing, item.get("contradicts"))
            stated = _named(existing, item.get("stated_by"))
            kept.append(
                Correction(
                    turn=turn,
                    subject=subject,
                    claim=_one_line(item.get("claim")),
                    instruction=instruction,
                    memory_key=str(wrong.get("memory_key") or ""),
                    memory_sha256=str(wrong.get("content_sha256") or ""),
                    stated_key=str(stated.get("memory_key") or ""),
                )
            )
    return kept, drops


def listed_turns(items: Iterable[Mapping[str, Any]], size: int) -> set[int]:
    """The turns of a window of `size` messages that the items name, whether or not the
    item holds or is read (`validate`): the turns the call reported."""
    return {t for item in items if (t := _index(item.get("turn"), size)) is not None}


def _named(existing: Sequence[Mapping[str, Any]], index: Any) -> Mapping[str, Any]:
    """The memory of `existing` an item names by index, {} for none."""
    i = _index(index, len(existing))
    return {} if i is None else existing[i]


def _words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if len(w) >= 3}


def pick_served(
    heads: Sequence[tuple[str, str]],
    order: Sequence[str],
    user_text: str,
    limit: int = SERVED_HEADS,
) -> list[str]:
    """The keys of `heads` (key, value) the user turns share a word of three or more letters
    with, most shared words first, then the later in `order` (the newer served) first; at
    most `limit`."""
    said = _words(user_text)
    position = {k: i for i, k in enumerate(order)}
    scored = [
        (len(said & _words(f"{key.replace('_', ' ')} {value}")), position.get(key, -1), key)
        for key, value in heads
    ]
    ranked = sorted((s for s in scored if s[0] >= 1), key=lambda s: (-s[0], -s[1]))
    return [key for _, _, key in ranked[:limit]]


def served_order(
    stash: Sequence[str], receipts: Sequence[str], limit: int = SERVED_READ
) -> list[str]:
    """The served keys oldest first, at most `limit` per source: `stash` comes first-served
    first (the plugin's order), `receipts` newest first (the read). A key in both keeps its
    stash place."""
    keys = [k for k in (*reversed(receipts[:limit]), *stash[-limit:]) if k]
    last = {k: i for i, k in enumerate(keys)}
    return [k for i, k in enumerate(keys) if last[k] == i]


def served_since(
    msgs: Iterable[Mapping[str, Any]], observation_date: str | None, now: datetime | None = None
) -> datetime:
    """The earliest a read could have served the window (naive UTC): a day before its
    earliest turn time, else a day before its observation date, else two days ago."""
    times = [t for m in msgs if (t := parse_iso_dt(m.get("timestamp"))) is not None]
    if times:
        return min(times) - timedelta(days=1)
    observed = parse_iso_dt(observation_date)
    if observed is not None:
        return datetime.combine(observed.date(), datetime.min.time()) - timedelta(days=1)
    return (now or naive_utc_now()) - timedelta(days=2)


def observed_at(m: Mapping[str, Any], observation_date: str | None, now: datetime) -> datetime:
    """When a turn was said: its own time, else its observation date at 00:00 UTC, else
    `now`."""
    said = parse_iso_dt(m.get("timestamp"))
    if said is not None:
        return said
    observed = parse_iso_dt(observation_date)
    return datetime.combine(observed.date(), datetime.min.time()) if observed else now


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def turn_key(m: Mapping[str, Any]) -> str:
    """The turn's id in its conversation, else a hash of what it is: the same turn in a
    later window of the session gets the same key."""
    return (
        str(m.get("msg_id") or "")
        or _digest(
            str(m.get("role") or ""), str(m.get("content") or ""), str(m.get("timestamp") or "")
        )[:24]
    )


def event_id(org: str, namespace: str, session_id: str, turn: str, kind: str) -> str:
    """One row per turn and kind: a replayed or re-extracted window replaces its rows."""
    return _digest(org, namespace, session_id, turn, kind)[:32]


def canonical_subject(subject: str) -> str:
    """The words of a subject that passed `validate` in one order, so `manager_package`
    groups with `package_manager`."""
    return "_".join(sorted(set(subject.split("_"))))


def group_key(repo: str, stated_key: str, memory_key: str, subject: str) -> str:
    """What repeated corrections share, within one repository: the memory already stating
    the instruction, else the memory corrected, else the subject."""
    return _digest(repo, stated_key or memory_key or canonical_subject(subject))[:16]


def offer_id(group: str) -> str:
    return OFFER_PREFIX + group


def offer_group(offer: str) -> str:
    """The group key an offer id names: the id without its prefix."""
    return offer.removeprefix(OFFER_PREFIX)


def team_key(group: str) -> str:
    """The key a `team` accept writes: one per group, never ending in a person's hex."""
    return KEY_PREFIX + group


def me_key(group: str, org: str, owner: str) -> str:
    """The key a `me` accept writes: the group and the 16 hex of the owner's person tag,
    so two authors' rows never share a key and none is a team key."""
    return f"{KEY_PREFIX}{group}_{person_tag(org, owner).removeprefix(PERSON_PREFIX)}"


def decision_id(org: str, namespace: str, author: str, group: str, kind: str, *salt: str) -> str:
    """The event id of an offer decision row: one accept per author and group; a decline
    salted with its time, so each decline is a row of its own."""
    return _digest(org, namespace, author, group, kind, *salt)[:32]


def repo_tag(tags: Iterable[str]) -> str:
    """The capture's first `repo:` tag, else its first `project:` tag, else ''."""
    listed = [str(t) for t in tags]
    for prefix in ("repo:", "project:"):
        if tag := next((t for t in listed if t.startswith(prefix)), ""):
            return tag
    return ""


def week_start(d: date) -> date:
    """The Monday of `d`'s ISO week."""
    return d - timedelta(days=d.weekday())


def iso_week(d: date) -> str:
    """`d`'s ISO week as `2026-W07`."""
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"
