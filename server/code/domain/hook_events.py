"""The events a coding agent's code hook posts to `code.hook_events`: the closed decision,
reason and follow-up sets it writes, one event's shape, and the per-event checks that keep
or drop each one. Pure: the handler stamps identity, digests and inserts."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field, ValidationError

from server.core.relative_paths import without_dot_slashes

# The client's tool name: a shell call names its program (`Bash:cat`, `Shell:rg`).
TOOL_RE = (
    r"^(Read|Grep|Bash:[a-z][a-z0-9-]{0,23}|Shell:[a-z][a-z0-9-]{0,23}"
    r"|read_file|grep_search|[A-Za-z_]{1,32})$"
)
# The ops a hook answer may name in `answer_tool`: the report counts an answer followed
# when the session calls the named op within the outcome window.
ANSWER_OPS: tuple[str, ...] = (
    "code.symbol",
    "code.read",
    "code.outline",
    "code.grep",
    "code.search",
    "code.callers",
)
# In the order of the table's Enum8 values.
Decision = Literal["answered", "ran_locally", "no_full_answer", "observed"]
DECISIONS: tuple[str, ...] = get_args(Decision)
RAN_LOCALLY_REASONS: frozenset[str] = frozenset(
    {
        "modified",
        "untracked",
        "targeted_span",
        "under_max_lines",
        "not_indexed",
        "binary",
        "single_file_grep",
        "file_grep_lines",
        "tree_content_grep",
        "file_list_grep",
        "compound_command",
        "cap_spent",
        "symbol_grep_spent",
        "budget_unrecorded",
        # a file in the committed or base diff against the indexed commit
        "changed_since_index",
        # the hook could not prove the checkout's base against the indexed commit
        "index_base_unknown",
        "base_diff_capped",
        # the identical refused call, repeated: it runs
        "repeat_allowed",
        # LOOM_CODE_SHUNT=off or local_first
        "shunt_off",
    }
)
NO_FULL_ANSWER_REASONS: frozenset[str] = frozenset(
    {"index_timeout", "index_empty", "index_partial", "index_ambiguous", "index_error"}
)
REASONS_BY_DECISION: dict[str, frozenset[str]] = {
    "answered": frozenset({""}),
    "ran_locally": RAN_LOCALLY_REASONS,
    "no_full_answer": NO_FULL_ANSWER_REASONS,
    # tool_follow: a call of the Loom tool an answer named, never refused and not checked
    "observed": frozenset({"refusal_unverified", "tool_follow"}),
}
# In the order of the table's Enum8 values: for a hook answer the precedence of its
# follow-ups; fell_back follows an MCP answer only.
Follow = Literal["none", "followed", "worked_around", "re_ran", "fell_back"]
FOLLOWS: tuple[str, ...] = get_args(Follow)
# Why a posted event was not stored: `log_off` is the handler's, the rest are
# `validate_batch`'s.
DROPPED_REASONS: tuple[str, ...] = (
    "invalid",
    "stale_ts",
    "future_ts",
    "unknown_reason",
    "log_off",
)
MAX_EVENTS = 200  # not a setting: the op's schema, which every SDK is generated from
# The ts window around the server's clock: an event outside it carries a client clock to
# distrust.
STALE_AFTER = timedelta(days=30)
FUTURE_SKEW = timedelta(minutes=10)

_SHA = r"^([0-9a-f]{40})?$"
_EVENT_ID = r"[0-9a-f]{20}"
_DRIVE = re.compile(r"^[A-Za-z]:")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class CodeHookEvent(BaseModel):
    """One checked local read or search; validated per event: a bad event is dropped,
    never a 422."""

    event_id: str = Field(
        pattern=f"^{_EVENT_ID}$",
        description="12 hex digits of ms then 8 random hex digits, from the hook.",
    )
    ts_ms: int = Field(ge=0, description="When the hook judged the call, Unix milliseconds.")
    tool: str = Field(
        pattern=TOOL_RE,
        description="The client's tool name; a shell call names its program, as Bash:cat.",
    )
    path: str = Field(
        "", max_length=1024, description="Repository-relative path read or searched; '' for none."
    )
    start_line: int = Field(0, ge=0, description="First line of a ranged read; 0 for none.")
    end_line: int = Field(0, ge=0, description="Last line of a ranged read; 0 for none.")
    pattern: str = Field(
        "", max_length=256, description="A search pattern after the hook's secret redaction."
    )
    decision: Decision
    reason: str = Field(
        "",
        max_length=48,
        description=(
            "Why the call ran locally, why the index had no full answer, refusal_unverified, "
            "or tool_follow."
        ),
    )
    tokens: int = Field(
        0, ge=0, le=50_000_000, description="Estimated tokens of the local result replaced or read."
    )
    answer_tokens: int = Field(
        0, ge=0, le=1_000_000, description="Estimated tokens of the refusal text."
    )
    answer_op: str = Field("", max_length=64, description="The code op that produced the answer.")
    answer_tool: str = Field(
        "", max_length=64, description="The op the answer told the agent to call next; '' for none."
    )
    as_of_commit: str = Field("", pattern=_SHA)
    base_commit: str = Field("", pattern=_SHA)
    follows_event: str = Field(
        "",
        pattern=f"^({_EVENT_ID})?$",
        description="event_id of the hook answer this call follows up.",
    )
    follows_trace: str = Field(
        "", max_length=64, description="trace_run_id of the MCP answer this call follows up."
    )
    follow: Follow = "none"
    trace_run_id: str = Field(
        "", max_length=64, description="The answer op's trace id, for an answered call."
    )


@dataclass
class Batch:
    """The events kept, in posted order, and the count dropped per `DROPPED_REASONS` key."""

    accepted: list[CodeHookEvent] = field(default_factory=list)
    dropped: Counter[str] = field(default_factory=Counter)


def validate_batch(raw_events: list[dict[str, Any]], *, now: datetime) -> Batch:
    """Each posted event kept or dropped on its own, under the first check it fails:
    its shape, a repeated `event_id`, a reason its decision does not take, a path that is
    not repository-relative, a span that ends before it starts, a follow-up without
    exactly one answer to follow, then a `ts` outside the window around `now`. A kept
    event's path loses a leading `./`. Never raises."""
    batch = Batch()
    seen: set[str] = set()
    now_ms = now.timestamp() * 1000
    oldest_ms = now_ms - STALE_AFTER.total_seconds() * 1000
    newest_ms = now_ms + FUTURE_SKEW.total_seconds() * 1000
    for raw in raw_events:
        event = _parsed(raw)
        reason = "invalid" if event is None else _dropped(event, seen, oldest_ms, newest_ms)
        if event is None or reason:
            batch.dropped[reason] += 1
            continue
        seen.add(event.event_id)
        batch.accepted.append(event)
    return batch


def _parsed(raw: dict[str, Any]) -> CodeHookEvent | None:
    """The event, its path without a leading `./`; None for one of the wrong shape."""
    try:
        event = CodeHookEvent.model_validate(raw)
    except ValidationError:
        return None
    return event.model_copy(update={"path": without_dot_slashes(event.path)})


def _dropped(event: CodeHookEvent, seen: set[str], oldest_ms: float, newest_ms: float) -> str:
    """The reason `event` is dropped, or '' when it is kept."""
    if event.event_id in seen:
        return "invalid"
    if event.reason not in REASONS_BY_DECISION[event.decision]:
        return "unknown_reason"
    if not _repository_relative(event.path):
        return "invalid"
    if event.end_line and event.end_line < event.start_line:
        return "invalid"
    # A follow-up names exactly one answer, and only a follow-up names one.
    if bool(event.follows_event) + bool(event.follows_trace) != int(event.follow != "none"):
        return "invalid"
    if event.ts_ms < oldest_ms:
        return "stale_ts"
    if event.ts_ms > newest_ms:
        return "future_ts"
    return ""


def _repository_relative(path: str) -> bool:
    """'' (no path) or a path inside the checkout: no root, home, drive or backslash
    root, no `..` segment, no control character."""
    if not path:
        return True
    if path.startswith(("/", "~", "\\")) or _DRIVE.match(path) or _CONTROL.search(path):
        return False
    return ".." not in re.split(r"[/\\]", path)
